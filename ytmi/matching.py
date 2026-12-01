"""Text normalization and scoring of search results."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Iterable

from .constants import (BAD, GOOD, JUNK_WORDS, REVIEW, SAFE, SCORE_GOOD,
                        SCORE_REVIEW, SCORE_SAFE)

_PUNCT = str.maketrans({
    "’": "'", "‘": "'", "`": "'", "´": "'",
    "–": "-", "—": "-", "‐": "-",
    "“": '"', "”": '"',
})
_BRACKETS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}")
_FEAT_RE = re.compile(r"\s(?:feat\.?|ft\.|featuring)\s.*$")
# " - Remastered 2011", " - Radio Edit", " - Live at ..." etc.
_VERSION_SUFFIX_RE = re.compile(
    r"\s-\s[^-]*\b(?:remaster(?:ed)?|version|edit|mix|live|mono|stereo|"
    r"acoustic|demo|single|radio|bonus|deluxe)\b.*$"
)
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:,|;|/|&|\+|\sx\s|\sand\s|\se\s|\svs\.?\s|"
    r"\s(?:feat\.?|ft\.|featuring|with)\s)\s*"
)
_NON_WORD_RE = re.compile(r"[\W_]+")
_SPACES_RE = re.compile(r"\s+")
_JUNK_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in JUNK_WORDS) + r")\b")


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _clean(text: str, drop_brackets: bool = True) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower().translate(_PUNCT)
    text = _VERSION_SUFFIX_RE.sub("", text)
    if drop_brackets:
        text = _BRACKETS_RE.sub(" ", text)
    text = _FEAT_RE.sub("", text)
    text = text.replace("&", " and ").replace("+", " and ")
    text = strip_accents(text)
    text = text.replace("'", "")
    # Keeps letters/digits of any script (Japanese, Cyrillic, ...)
    text = _NON_WORD_RE.sub(" ", text)
    return _SPACES_RE.sub(" ", text).strip()


@lru_cache(maxsize=65536)
def normalize(text: str) -> str:
    """Comparable text: lowercase, no accents, punctuation or brackets."""
    result = _clean(text)
    if not result:
        # Titles like "(Untitled)" would be empty without their brackets
        result = _clean(text, drop_brackets=False)
    return result


@lru_cache(maxsize=65536)
def normalize_artist(text: str) -> str:
    result = normalize(text)
    if result.startswith("the "):
        result = result[4:]
    return result


@lru_cache(maxsize=16384)
def split_artists(text: str) -> tuple[str, ...]:
    raw = unicodedata.normalize("NFKC", text or "").lower()
    parts = _ARTIST_SPLIT_RE.split(raw)
    return tuple(p for p in (normalize_artist(x) for x in parts) if p)


def ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    sm = SequenceMatcher(None, a, b)
    if sm.real_quick_ratio() == 0:   # cheap upper bound
        return 0.0
    return sm.ratio()


def result_artist_names(result: dict) -> list[str]:
    return [a.get("name", "") for a in (result.get("artists") or [])
            if isinstance(a, dict) and a.get("name")]


def _album_name(result: dict) -> str:
    album = result.get("album")
    return (album.get("name") or "") if isinstance(album, dict) else ""


def _thumbnail(result: dict) -> str:
    thumbs = [t for t in (result.get("thumbnails") or []) if isinstance(t, dict) and t.get("url")]
    if not thumbs:
        return ""
    # The smallest one that is at least 60px wide, otherwise the largest
    thumbs.sort(key=lambda t: t.get("width") or 0)
    for t in thumbs:
        if (t.get("width") or 0) >= 60:
            return t["url"]
    return thumbs[-1]["url"]


@dataclass
class Wanted:
    """The requested song, normalized once."""
    title: str
    artist: str
    norm_title: str = field(init=False)
    norm_artist: str = field(init=False)
    artist_parts: tuple[str, ...] = field(init=False)
    junk: frozenset[str] = field(init=False)

    def __post_init__(self):
        self.norm_title = normalize(self.title)
        self.norm_artist = normalize_artist(self.artist)
        self.artist_parts = split_artists(self.artist) or (self.norm_artist,)
        self.junk = frozenset(_JUNK_RE.findall(f"{self.title} {self.artist}".lower()))


def artist_similarity(wanted: Wanted, result_names: list[str]) -> float:
    """
    Compares the requested artist with the result's artists.
    "Daft Punk" vs ["Daft Punk", "Pharrell Williams"] -> 1.0
    """
    full = wanted.norm_artist
    primary = wanted.artist_parts[0]

    best = ratio(full, normalize_artist(", ".join(result_names)))
    for name in result_names:
        part = normalize_artist(name)
        if part == primary or part == full:
            return 1.0
        best = max(best, ratio(primary, part), ratio(full, part))
    return best


def has_junk(wanted: Wanted, result: dict) -> bool:
    found = " ".join([result.get("title") or "", ", ".join(result_artist_names(result)),
                      _album_name(result)]).lower()
    return any(w not in wanted.junk for w in _JUNK_RE.findall(found))


def score_result(wanted: Wanted, result: dict) -> int:
    found_title = normalize(result.get("title") or "")
    title_sim = ratio(wanted.norm_title, found_title)
    artist_sim = artist_similarity(wanted, result_artist_names(result))

    exact_title = bool(wanted.norm_title) and wanted.norm_title == found_title
    exact_artist = artist_sim >= 0.999

    if exact_title and exact_artist:
        score = 300
    elif exact_title and artist_sim >= 0.80:
        score = 260
    elif exact_artist and title_sim >= 0.85:
        score = 250
    elif title_sim >= 0.90 and artist_sim >= 0.90:
        score = 240
    else:
        score = title_sim * 120 + artist_sim * 120
        if result.get("resultType") == "song":
            score += 20

    # Karaoke, covers, nightcore...: never added automatically.
    if has_junk(wanted, result):
        score = min(score - 60, SCORE_GOOD - 1)

    return int(round(score))


def classify_score(score: int) -> str:
    if score >= SCORE_SAFE:
        return SAFE
    if score >= SCORE_GOOD:
        return GOOD
    if score >= SCORE_REVIEW:
        return REVIEW
    return BAD


def make_candidate(result: dict, score: int | None) -> dict:
    return {
        "video_id": result.get("videoId") or "",
        "title": result.get("title") or "",
        "artist": ", ".join(result_artist_names(result)),
        "album": _album_name(result),
        "duration": result.get("duration") or "",
        "result_type": result.get("resultType") or "",
        "thumb": _thumbnail(result),
        "score": score,
    }


def rank(title: str, artist: str, results: Iterable[dict]) -> list[dict]:
    """Candidates sorted by score, best first."""
    wanted = Wanted(title, artist)
    scored = [(score_result(wanted, r), r) for r in results]
    scored.sort(key=lambda x: x[0], reverse=True)
    return [make_candidate(r, s) for s, r in scored]


# ---------------- links and IDs ----------------

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VIDEO_URL_RES = [re.compile(p) for p in (
    r"[?&]v=([A-Za-z0-9_-]{11})",
    r"youtu\.be/([A-Za-z0-9_-]{11})",
    r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})",
)]


def parse_video_id(text: str) -> str | None:
    """Accepts a video ID or a music.youtube.com / youtube.com / youtu.be link."""
    text = (text or "").strip()
    if _VIDEO_ID_RE.match(text):
        return text
    for pattern in _VIDEO_URL_RES:
        m = pattern.search(text)
        if m:
            return m.group(1)
    return None


def parse_playlist_id(text: str) -> str | None:
    text = (text or "").strip()
    m = re.search(r"[?&]list=([A-Za-z0-9_-]+)", text)
    if m:
        return m.group(1)
    if re.match(r"^[A-Za-z0-9_-]{10,}$", text):
        return text
    return None

"""Shared constants: file names, timings, score thresholds and verdicts."""

from __future__ import annotations

# Each song list keeps its progress in a folder next to it:
#   rock.txt  ->  rock.txt.ytmusic/{state.json, results.csv, links.txt}
PROJECT_SUFFIX = ".ytmusic"
STATE_FILE = "state.json"
RESULTS_FILE = "results.csv"
LINKS_FILE = "links.txt"

# ---- searching ----
SEARCH_WORKERS = 3           # searches running in parallel
REQUEST_INTERVAL = 0.35      # minimum gap between two requests (across all threads)
MAX_REQUEST_INTERVAL = 12.0  # upper bound of the automatic slow-down (HTTP 429)
SEARCH_LIMIT = 10            # results requested per search
MAX_ALTERNATIVES = 5         # alternatives kept for manual review
RETRY_DELAYS = [3, 8, 15, 30]  # waits between attempts (5 attempts in total)

# ---- adding ----
ADD_DELAY = 0.5
ADD_BATCH_SIZE = 25

# ---- saving ----
SAVE_INTERVAL = 2.0          # at most one save every N seconds while a job runs

SCORE_SAFE = 250
SCORE_GOOD = 200
SCORE_REVIEW = 150

# Verdicts
PENDING = "pending"          # not searched yet
SAFE = "safe"
GOOD = "good"
REVIEW = "review"
BAD = "bad"
NOT_FOUND = "not_found"
ERROR = "error"              # search failed: retried on the next run
MANUAL = "manual"            # picked by hand
SKIPPED = "skipped"          # excluded by hand

ADDABLE = frozenset({SAFE, GOOD, MANUAL})
NEEDS_REVIEW = frozenset({REVIEW, BAD, NOT_FOUND})
VERDICT_ORDER = [SAFE, GOOD, MANUAL, REVIEW, BAD, NOT_FOUND, ERROR, SKIPPED, PENDING]

# How each verdict is shown to people
LABELS = {
    SAFE: "Safe", GOOD: "Good", MANUAL: "Manual", REVIEW: "Review", BAD: "Bad",
    NOT_FOUND: "Not found", ERROR: "Error", SKIPPED: "Skipped", PENDING: "Pending",
}


def label(verdict: str) -> str:
    return LABELS.get(verdict, verdict)

# Words that almost always mean the wrong version. If they appear in a result
# but not in the requested song, the match is capped below good, so it is never
# added automatically. Live/remix/remaster are not penalized: they can be the
# right official version.
JUNK_WORDS = [
    "karaoke", "cover", "tribute", "reaction", "tutorial", "8d audio",
    "nightcore", "sped up", "slowed", "instrumental", "made famous by",
    "in the style of", "originally performed",
]

PRIVACY_CHOICES = ["private", "unlisted", "public"]


def watch_url(video_id: str) -> str:
    return f"https://music.youtube.com/watch?v={video_id}"


def playlist_url(playlist_id: str) -> str:
    return f"https://music.youtube.com/playlist?list={playlist_id}"


def command() -> str:
    """How to start the importer, as the user did: for the hints in messages."""
    import os
    import sys
    name = os.path.basename(sys.argv[0] if sys.argv and sys.argv[0] else "")
    if name.endswith(".py") and name != "__main__.py":
        return f"python {name}"
    if name in ("__main__.py", "-m", "-c", ""):
        return "python -m ytmi"
    return name.removesuffix(".exe")         # the installed ytmusic-import command

#!/usr/bin/env python3
"""
YouTube Music Importer: turns a list of songs into a YouTube Music playlist.

    python ytmusic_import.py              # web interface (same as: gui)
    python ytmusic_import.py login        # sign in to YouTube Music (stored securely)
    python ytmusic_import.py all          # create the playlist, search, add
    python ytmusic_import.py --help       # every command

The code lives in the ytmi/ package. See README.md.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ytmi.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())

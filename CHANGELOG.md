# Changelog

## 0.2.2 (2026-12-01)

- The project moved to [github.com/devpacah/ytmusic-importer](https://github.com/devpacah/ytmusic-importer). Install with `pipx install git+https://github.com/devpacah/ytmusic-importer.git`. The old address still redirects for now.
- No changes to the program itself.

## 0.2.1 (2026-12-01)

The first release.

### What it does

- Turns a list of songs into a YouTube Music playlist: it searches every song, scores how well each result matches, adds the confident matches by itself, and lets you review the doubtful ones.
- Works from a web interface that runs on your own computer, or from the terminal. Progress is saved as it goes, so you can stop and resume at any time.

### Song lists

- Reads plain text and Markdown lists (`Artist - Title`), CSV and TSV tables, M3U/M3U8 and XSPF playlists.
- Opens the exports of Exportify, TuneMyMusic, Soundiiz and the Apple Music app directly.
- Converts Spotify's own "Download your data" export into one list per playlist, including your liked songs (`convert` command, or *From Spotify…* in the interface).
- Each list is its own playlist, with its progress kept in a `.ytmusic` folder next to it.

### Signing in

- Recommended: use the YouTube sign-in of a browser you are already signed in with. Nothing is copied or stored, and it doesn't go stale.
- Alternatively, paste request headers. They are kept in the system keychain or in a file encrypted with your passphrase.
- If a sign-in expires during an import, the importer picks up the browser's current sign-in by itself, or lets you sign in again and resume.

### Security

- The local web interface is reachable only from your own browser, through a single-use link.
- CSV files the importer writes can't run spreadsheet formulas.
- Report security problems privately: see [`SECURITY.md`](SECURITY.md).

### Install

- `pipx install git+https://github.com/devpacah/ytmusic-importer.git`, then run `ytmusic-import`.
- Or clone the repository and `pip install -r requirements.txt`.
- Tested on Linux, Windows and macOS with Python 3.10 to 3.14.

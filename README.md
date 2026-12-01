# YouTube Music Importer

Turn a plain list of songs (`Artist - Title`, or a CSV export from Spotify & co.) into a YouTube Music playlist.

It searches every song on YouTube Music, scores how well each result matches, adds the confident matches automatically, and lets you review the doubtful ones by hand. You can do all of this from a **web interface that runs on your own computer** or from the **terminal**. Progress is saved as it goes, so you can stop at any time and pick up where you left off.

> **Unofficial tool.** This project is not affiliated with or endorsed by YouTube or Google. It talks to YouTube Music through [ytmusicapi](https://github.com/sigma67/ytmusicapi), an unofficial library that uses your own signed-in browser session, the same approach as other playlist-transfer tools. YouTube's Terms of Service restrict automated access, so use it for personal, non-commercial purposes and at your own risk.

---

## Contents

1. [Install](#1-install)
2. [Signing in to YouTube Music](#2-signing-in-to-youtube-music)
3. [How your sign-in is protected](#3-how-your-sign-in-is-protected)
4. [Preparing your song list](#4-preparing-your-song-list)
5. [Using the web interface](#5-using-the-web-interface)
6. [Using the command line](#6-using-the-command-line)
7. [How matching works](#7-how-matching-works)
8. [Files and folders](#8-files-and-folders)
9. [Troubleshooting](#9-troubleshooting)
10. [Project layout and development](#10-project-layout-and-development)
11. [License](#11-license)

---

## 1. Install

You need **Python 3.10+** and a web browser.

```bash
git clone https://github.com/Fridgepacah/ytmusic-importer.git
cd ytmusic-importer
python -m venv .venv
source .venv/bin/activate          # fish: source .venv/bin/activate.fish
pip install -r requirements.txt
```

`requirements.txt` installs:

| Package | Why |
|---|---|
| [`ytmusicapi`](https://github.com/sigma67/ytmusicapi) | talks to YouTube Music |
| [`keyring`](https://pypi.org/project/keyring/) | stores your sign-in in the system keychain |
| [`cryptography`](https://pypi.org/project/cryptography/) | encrypts the sign-in when no keychain is available |

**About the keychain:**

- **Windows** uses Windows Credential Manager, and **macOS** uses the Keychain. Nothing extra is needed.
- **Linux** needs a Secret Service provider. **KDE Wallet** (KWallet 5.97+) or **GNOME Keyring** both work, and most desktops already run one.
- If there is no provider (headless servers, minimal window managers), the importer falls back to an **encrypted file** protected by a passphrase (see [section 3](#3-how-your-sign-in-is-protected)).

Run `python ytmusic_import.py account` to see which one you have.

---

## 2. Signing in to YouTube Music

YouTube Music has no official API for personal playlists. The importer therefore uses **your logged-in browser session**: you copy the request headers your browser sends to music.youtube.com, once. The importer keeps only the cookie and account-selection headers from them and stores those securely.

### Step 1: copy the request headers from your browser

1. Open **https://music.youtube.com** in Firefox or Chrome. Make sure you are signed in to the account that should own the playlist.
2. Open the developer tools (**F12**) and go to the **Network** tab.
3. Type **`browse`** in the filter box, then reload the page (or click *Library*).
4. Click a **POST** request named `browse?…` with status **200**.
5. Copy its request headers:
   - **Firefox:** right-click the request, then **Copy Value → Copy Request Headers**.
   - **Chrome / Edge / Brave:** in the **Headers** tab, under **Request Headers**, select everything from `accept: */*` to the end of that section and copy it.

The text must contain a `cookie:` line that includes `__Secure-3PAPISID`. If it doesn't, try another `browse` request.

### Step 2a: sign in from the web interface

Start the interface (`python ytmusic_import.py`), then:

1. Click **Sign in…** in the *YouTube Music account* card.
2. Paste the headers. The text is masked; tick *Show what I pasted* if you want to see it.
3. Click **Sign in**.

The importer checks the headers with YouTube Music before saving anything, then shows which account you are signed in as. If no keychain is available, the dialog also asks you to choose a passphrase.

### Step 2b: sign in from the terminal

```bash
python ytmusic_import.py login
```

Paste the headers and press **Ctrl-D**. They are not echoed to the screen or kept in your shell history; you only see a character counter. The importer then checks them with YouTube Music and stores them.

Other ways:

```bash
# straight from the clipboard (Wayland / X11 / macOS)
wl-paste | python ytmusic_import.py login
xclip -o -selection clipboard | python ytmusic_import.py login
pbpaste | python ytmusic_import.py login

# from a file, for example a browser.json from an older version or from `ytmusicapi browser`;
# --delete-file overwrites and deletes that file once the sign-in is safely stored
python ytmusic_import.py login --from-file ~/ytmusic-import/browser.json --delete-file

# choose where it is stored (default: keychain if available, otherwise encrypted file)
python ytmusic_import.py login --store file
```

### Checking and signing out

```bash
python ytmusic_import.py account   # where it is stored + which account YouTube Music sees
python ytmusic_import.py logout    # delete the stored sign-in from this computer
```

In the interface, use **Check** and **Sign out** in the account card.

**One sign-in is shared by the CLI and the interface.** Sign in from either, then use both.

### How long it lasts and how to revoke it

- The sign-in keeps working **as long as that browser session stays signed in**, usually for months.
- If you **sign out of YouTube in that browser**, the copied session is invalidated everywhere, the importer included. You then need to sign in again.
- To revoke it from anywhere, go to your Google Account → **Security → Your devices**, and sign out the browser you copied the headers from.
- If you have several Google accounts in the browser, `x-goog-authuser` picks one (`0` = first). Copy the headers while the right account is active.

---

## 3. How your sign-in is protected

The copied cookie is as powerful as your Google login inside that browser session. It is treated accordingly:

| | |
|---|---|
| **Minimal data** | Only `cookie`, `x-goog-authuser`, `x-goog-pageid` and `user-agent` are kept. Everything else is dropped. The `authorization` hash is recomputed for every request and never stored. |
| **System keychain (default)** | Stored through `keyring`: Secret Service (KWallet / GNOME Keyring), macOS Keychain or Windows Credential Manager. It is encrypted at rest by your OS and unlocked with your user session. |
| **Encrypted file (fallback)** | `credentials.enc` in your config folder, encrypted with **AES-256-GCM**. The key is derived from your passphrase with **scrypt** (N=2¹⁷, r=8, p=1). The file and folder are readable only by you (`0600` / `0700`), and any tampering is detected. The passphrase needs at least 10 characters and is never stored. You enter it when you start a command (CLI) or with **Unlock…** (interface). |
| **Never in the project folder** | No `browser.json` sits next to your lists, so it can't end up in a backup, a zip or a git commit by accident. Saving to one store deletes any copy in the other, and plain-text files are overwritten before being deleted. |
| **Memory only while running** | The interface loads the sign-in into the importer's memory. It is **never sent to the web page**, and secrets are scrubbed from logs and error messages. |
| **Local interface locked down** | See below. |

**How the local interface is locked down:**

- It listens on `127.0.0.1` only and checks the `Host` header, which blocks DNS rebinding.
- It opens with a **single-use link**. The token is exchanged for an `HttpOnly`, `SameSite=Strict` session cookie, and a new single-use link is printed for any other browser.
- Every request that changes something must come from the page itself: the `Origin`, `Sec-Fetch-Site` and a custom header are all checked.
- Pages are served with a strict Content-Security-Policy (no inline scripts, no framing), `X-Frame-Options: DENY` and `no-referrer`.

### Why not "Sign in with Google" (OAuth)?

ytmusicapi does support OAuth. However, it requires **you to create your own Google Cloud project**, enable the YouTube Data API, configure a consent screen and create an OAuth client. You then have to keep the client secret and the refresh token safe as well. YouTube Music has also restricted OAuth clients at times.

That is more work, and more secrets to protect, for no real security gain in a personal tool. The browser-session approach plus keychain storage is both simpler and well protected.

---

## 4. Preparing your song list

### Text file (`list.txt`)

One song per line, `Artist - Title`:

```text
# Lines starting with # are comments; empty lines are ignored
Queen - Bohemian Rhapsody
Daft Punk - Get Lucky
Simon & Garfunkel - The Sound of Silence
LiSA - 紅蓮華
Massive Attack – Teardrop
```

- The **last** ` - ` on the line separates artist from title, so artists with ` - ` in their name work. En and em dashes (` – `, ` — `) are accepted too.
- Lines without a separator are skipped with a warning, and duplicates are skipped automatically.
- Non-Latin scripts and accents are fully supported.

### CSV file

Any `.csv` with a header row works, as long as it has a title column and an artist column. These column names are recognized (case-insensitive):

| Title column | Artist column |
|---|---|
| `title`, `track name`, `track`, `song`, `name` | `artist`, `artist name(s)`, `artists`, `artist name` |

That covers **Exportify** (Spotify playlist export) CSVs out of the box:

```bash
python ytmusic_import.py all -i liked_songs.csv --name "Liked songs"
```

---

## 5. Using the web interface

```bash
python ytmusic_import.py              # no command = interface
python ytmusic_import.py gui --port 9000 --no-browser -d ~/playlists/rock
```

It starts a small server on `127.0.0.1` (port 8765, or a free one if that is taken) and opens your browser with a **single-use link**.

- To open it in another browser, use the fresh link printed in the terminal.
- Stop it with **Ctrl+C**. It also exits by itself two minutes after the last tab is closed, but never while a job is running.

**Left column**
- **Project:** the song list and the project folder (*one folder = one playlist*). *Change* lets you type paths (with autocompletion) or pick a recent project, and *Edit list* edits the list in the page. You can also **drop a `.txt` / `.csv` file onto the window**.
- **YouTube Music account:** who you are signed in as and where the sign-in is stored, with *Sign in…*, *Unlock…*, *Check* and *Sign out*.
- **Playlist:** name, description and visibility of the new playlist, or the link of an existing one. Once the playlist exists, the folder stays linked to it.
- **Run:** *Search + add*, or the two steps separately. *Stop* stops cleanly and keeps everything done so far. Options: also add matches marked review, search bad / not-found songs again, and how many searches run in parallel.

**Main area**
- **Progress bar:** done/total, songs per second and time left.
- **Counters** (*All, Needs review, Ready, In playlist, Safe, Good…*): each one is a filter you can click. You can also type in the filter box (or press `/`).
- **Table:** stays fast even with very long lists. **Ctrl/Shift+click** selects several songs, which you can then *Accept*, *Exclude* or *Search again* in one go.
- **Log:** at the bottom (press `L`).

**Review panel:** click a song, or click *Review doubtful* to go through all the doubtful ones in turn.
- Each saved result shows its cover, album, duration and score.
- **▶** plays it inside the panel. **Use** picks it (→ manual) and moves on to the next song.
- Search with your own words, or paste any YouTube / YouTube Music link or video ID.
- **Accept** the current match, **Exclude** it (never add), or **Search again** on the next run.

**Keyboard shortcuts** (press `?` in the page)

| Key | Action | Key | Action |
|---|---|---|---|
| `j` / `↓`, `k` / `↑` | next / previous song | `1`–`9` | use result N |
| `Enter` | open the review panel | `Shift`+`1`–`9` | play result N |
| `N` | next song needing review | `P` | play the current match |
| `A` / `X` / `R` | accept / exclude / search again | `S` | search with your own words |
| `/` | filter | `L` | show / hide the log |
| `Esc` | close | `?` | all shortcuts |

### Optional: menu launcher (Linux)

Save this as `~/.local/share/applications/ytmusic-import.desktop` and adjust the paths:

```ini
[Desktop Entry]
Type=Application
Name=YouTube Music Importer
Exec=/home/you/ytmusic-import/.venv/bin/python /home/you/ytmusic-import/ytmusic_import.py gui
Path=/home/you/ytmusic-import
Icon=multimedia-audio-player
Terminal=false
Categories=AudioVideo;Audio;
```

---

## 6. Using the command line

```bash
python ytmusic_import.py <command> [options]      # options come after the command
python ytmusic_import.py <command> --help         # options of one command
```

### Commands

| Command | What it does |
|---|---|
| `gui` | Open the web interface (the default when no command is given). |
| `login` | Sign in to YouTube Music (see [section 2](#2-signing-in-to-youtube-music)). |
| `logout` | Delete the stored sign-in. |
| `account` | Show where the sign-in is stored and which account YouTube Music sees. |
| `search` | Search all songs not searched yet, save the results, and list the doubtful ones. |
| `review` | Go through the doubtful songs (review, bad, not found) interactively. |
| `add` | Create the playlist if needed and add the safe, good and manual matches. |
| `all` | Create the playlist, then `search`, then `add`. |
| `links` | Write `youtube_music_links.txt` (every found song except excluded ones). |
| `status` | Summary: sign-in, playlist, counts per verdict, how many are added. |

### Options

| Option | Commands | Meaning |
|---|---|---|
| `-d, --dir folder` | all project commands | Project folder (default: current folder). One folder per playlist. |
| `-i, --input file` | all project commands | Song list, `.txt` or `.csv` (default: `list.txt` in the project folder). |
| `-w, --workers n` | `search`, `all` | Searches in parallel, 1–8 (default 3). Use `1` to be extra gentle. |
| `--delay seconds` | `search`, `all` | Minimum pause between two requests across all workers (default 0.35). It grows automatically on HTTP 429. |
| `--redo bad,not_found` | `search`, `all` | Search songs with these verdicts again. |
| `--name name` | `add`, `all` | Name of the new playlist (skips the question). |
| `--description text` | `add`, `all` | Description of the new playlist. |
| `--privacy private\|unlisted\|public` | `add`, `all` | Visibility of the new playlist (default private). |
| `--playlist id_or_link` | `add`, `all` | Add to an existing playlist instead of creating one. |
| `--include-review` | `add`, `all` | Also add matches marked review. |
| `--from-file file`, `--delete-file`, `--store` | `login` | See [section 2](#step-2b-sign-in-from-the-terminal). |
| `--port port`, `--no-browser` | `gui` | Port of the local server, and whether to open the browser. |

If your sign-in is in the encrypted file, commands that talk to YouTube Music ask for the passphrase first.

### Typical session

```bash
python ytmusic_import.py login                    # once
python ytmusic_import.py search                   # 1. find everything
python ytmusic_import.py review                   # 2. fix the doubtful ones
python ytmusic_import.py add --name "My Mix"      # 3. create the playlist and fill it
```

Or all at once, unattended:

```bash
python ytmusic_import.py all -i liked.csv --name "Old Spotify likes" --description "Imported"
```

Several playlists from several lists:

```bash
python ytmusic_import.py all -i rock.txt -d projects/rock --name "Rock"
python ytmusic_import.py all -i jazz.txt -d projects/jazz --name "Jazz"
```

### Interactive review keys

```
1-9  use that alternative            a  accept the current match
u    paste a link / video ID         s  search with your own words
x    exclude (never add)             r  put back in the search queue
Enter  skip for now                  q  save and quit
```

### Stopping and resuming

Press **Ctrl+C** at any time (or **Stop** in the interface). Progress is saved every couple of seconds and whenever you stop, so running the same command again carries on where it stopped. Songs that failed with a network error are retried on the next run.

You can also edit the list between runs (add, remove or reorder lines): only new songs are searched.

---

## 7. How matching works

The importer searches YouTube Music (songs only) for `artist title`. If no good match turns up, it also tries `title artist` and a cleaned-up query. Each result gets a score:

| Score | Verdict | Added automatically? |
|---|---|---|
| ≥ 250 | **Safe**: title and artist match | ✅ |
| 200–249 | **Good**: very close | ✅ |
| 150–199 | **Review**: probably right, check it | only with `--include-review` |
| < 150 | **Bad**: probably wrong | ❌ |
| — | **Not found**: no results | ❌ |
| — | **Manual**: you picked it | ✅ |
| — | **Skipped**: you excluded it | ❌ |
| — | **Error**: the search failed (network) | retried next run |

Before comparing, the text is normalized, so these differences don't count:

- case and accents (`Beyoncé` = `Beyonce`);
- punctuation, and `&` versus `and`;
- a leading "The";
- `(feat. …)`;
- bracketed parts such as `(Remastered 2011)`;
- suffixes such as `- Radio Edit`.

For artists, any one of the credited artists can match.

Results containing **karaoke, cover, tribute, nightcore, sped up, slowed, instrumental, 8D audio, "made famous by", "in the style of"…** are capped below good, so they are never added automatically, unless your own list asks for that word. Live versions, remixes and remasters are not penalized.

The thresholds, delays and word list are in `ytmi/constants.py`.

---

## 8. Files and folders

**In the project folder** (one per playlist):

| File | What it is |
|---|---|
| `list.txt` | Your song list (default name). |
| `state.json` | The real state: every song, its verdict, the chosen match, the alternatives, whether it is added, and the playlist ID. Written atomically. |
| `results.csv` | Readable export of the same data, for spreadsheets. It is regenerated on every save, so editing it has no effect. |
| `youtube_music_links.txt` | One `https://music.youtube.com/watch?v=…` link per line (`links` / *Export links*). |

**In your config folder:** `~/.config/ytmusic-import/` on Linux, `%APPDATA%\ytmusic-import\` on Windows, `~/Library/Application Support/ytmusic-import/` on macOS. You can override it with the `YTMI_CONFIG_DIR` environment variable.

| File | What it is |
|---|---|
| `gui.json` | Interface preferences: recent folders and options. No secrets. |
| `credentials.enc` | Only if you use the encrypted-file storage. |

**Upgrading from an older version:**

- `browser.json` is **no longer used**. Import it once, which also deletes it securely:
  `python ytmusic_import.py login --from-file browser.json --delete-file`
- The old `state.txt` format is not converted. If you still have one, finish that import with the old version, or start a fresh project folder.

---

## 9. Troubleshooting

**"Not signed in" / "YouTube Music rejected the sign-in" / HTTP 401 or 403**
The session expired, for example because you signed out of YouTube in that browser. Copy the headers again and sign in again ([section 2](#2-signing-in-to-youtube-music)).

**"Could not read from the system keychain: is it locked?"**
Unlock your wallet / keyring (KWallet or GNOME Keyring) and try again. Alternatively, use `login --store file`.

**I forgot my passphrase**
It cannot be recovered. Run `logout`, then `login` again.

**The browser doesn't open, or the page says the link was already used**
Use the latest link printed in the terminal; each link works once. You can also restart the importer.

**Lots of errors during the search / HTTP 429**
YouTube is rate-limiting you. The importer slows down by itself. If it keeps happening, stop, wait a while, and resume with `--workers 1 --delay 2` (or *Parallel searches* = 1).

**"STATUS_FAILED (probably already in the playlist)" while adding**
YouTube refuses songs that are already in the playlist. This is usually harmless.

**"Could not read the playlist back"**
Reading a playlist sometimes trips a parser bug in ytmusicapi. The importer then relies on its own state, which never adds the same song twice from one project folder.

**A song was matched to the wrong version**
1. Fix it in the interface or with `review`: pick another result, search with other words, or paste the exact link.
2. Run *Add* again.
3. If the wrong version was already added, remove it in YouTube Music yourself. The importer never deletes anything from your playlists.

**I want to start over**
Delete `state.json` and `results.csv` from the project folder, or use a new folder.

---

## 10. Project layout and development

```
ytmusic_import.py        entry point
ytmi/cli.py              command line, terminal review, login/logout/account
ytmi/credentials.py      secure storage of the sign-in (keychain / encrypted file)
ytmi/importer.py         parallel search with rate limiting, playlist creation, adding
ytmi/matching.py         text normalization and scoring
ytmi/project.py          state.json / results.csv (batched saves, change notifications)
ytmi/songs.py            reading list.txt / CSV, atomic writes
ytmi/constants.py        thresholds, delays, file names, verdicts, junk words
ytmi/server.py           local web server: JSON API + live updates (Server-Sent Events)
ytmi/static/             the interface: index.html, app.css, app.js (no build step)
tests/                   tests with a fake YouTube Music and an in-memory keychain
```

Run the tests. They need no network or account, and they never touch your real keychain or config folder:

```bash
python -m unittest discover -s tests -v
```

`tests/data/golden_scores.json` holds 400 scores recorded from the previous version, so any change to the matching shows up as a failing test.

---

## 11. License

Copyright (C) 2026 Fridgepacah

This program is free software: you can redistribute it and/or modify it under the terms of the **GNU General Public License version 3** as published by the Free Software Foundation, or (at your option) any later version. It is distributed in the hope that it will be useful, but **without any warranty**; see the [`LICENSE`](LICENSE) file for the full text.

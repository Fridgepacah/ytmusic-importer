# YouTube Music Importer

Turn a list of songs into a YouTube Music playlist: a plain `Artist - Title` text or Markdown file, your Spotify data download, a CSV export from Exportify & co., the Apple Music app's export, or an M3U / XSPF playlist.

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

You need **Python 3.10+** and a web browser. There are two ways to install it.

**As a command (simplest).** With [pipx](https://pipx.pypa.io), which keeps it in its own environment:

```bash
pipx install git+https://github.com/Fridgepacah/ytmusic-importer.git
ytmusic-import --version
```

You then type `ytmusic-import` instead of `python ytmusic_import.py` in every example of this README, from any folder. To update: `pipx upgrade ytmusic-importer`.

That installs the latest code on `main`. To install a tested release instead, add its tag, for example `pipx install git+https://github.com/Fridgepacah/ytmusic-importer.git@v0.2.1`. The [releases page](https://github.com/Fridgepacah/ytmusic-importer/releases) lists them, and [`CHANGELOG.md`](CHANGELOG.md) says what changed in each.

**From a clone** (to read or change the code):

```bash
git clone https://github.com/Fridgepacah/ytmusic-importer.git
cd ytmusic-importer
python -m venv .venv
source .venv/bin/activate          # fish: source .venv/bin/activate.fish
pip install -r requirements.txt
```

Both install the same packages:

| Package | Why |
|---|---|
| [`ytmusicapi`](https://github.com/sigma67/ytmusicapi) | talks to YouTube Music |
| [`keyring`](https://pypi.org/project/keyring/) | stores your sign-in in the system keychain |
| [`cryptography`](https://pypi.org/project/cryptography/) | encrypts the sign-in when no keychain is available |
| [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) | only its cookie reader: lets the importer use your browser's YouTube sign-in |
| [`secretstorage`](https://pypi.org/project/SecretStorage/) (Linux) | lets yt-dlp decrypt the cookies of Chrome-like browsers |

**About the keychain:**

- **Windows** uses Windows Credential Manager, and **macOS** uses the Keychain. Nothing extra is needed.
- **Linux** needs a Secret Service provider. **KDE Wallet** (KWallet 5.97+) or **GNOME Keyring** both work, and most desktops already run one.
- If there is no provider (headless servers, minimal window managers), the importer falls back to an **encrypted file** protected by a passphrase (see [section 3](#3-how-your-sign-in-is-protected)).

Run `python ytmusic_import.py account` to see which one you have.

---

## 2. Signing in to YouTube Music

YouTube Music has no official API for personal playlists, so the importer uses **your signed-in browser session**. There are two ways to give it that session.

### Recommended: use your browser's sign-in

1. Open **https://music.youtube.com** in your usual browser and make sure you are signed in with the account that should own the playlists.
2. In the interface, click **Sign in…**, then **Use my Firefox sign-in** (or Chrome, Brave, Edge…: only the browsers installed on your computer are shown).
   From the terminal: `python ytmusic_import.py login` and pick your browser, or `python ytmusic_import.py login --browser firefox`.
3. If that browser is signed in to several Google accounts, choose which one should own the playlists.

That's it. **Nothing is copied or stored:** the importer only remembers *which* browser to use, and reads the YouTube cookies from that browser's own cookie store each time it starts. Your browser renews those cookies by itself, so the sign-in never goes stale as long as you stay signed in to YouTube there. If they change in the middle of a long import, the importer notices, reads them again and carries on.

Options for `login --browser`:

```bash
python ytmusic_import.py login --browser chrome --profile "Profile 1"   # a profile other than the last used one
python ytmusic_import.py login --browser firefox --account 1           # second Google account, without asking
```

Limits:

- **Chrome and Edge on Windows** encrypt their cookies so that other programs can't read them. Use Firefox there, or paste the headers (below).
- **Chrome-like browsers on Linux** keep the key in your keyring (KWallet / GNOME Keyring), which must be unlocked. That is normally the case once you are logged in to your desktop.
- **Safari** on macOS asks for "Full Disk Access" for the terminal.

### Alternative: paste the request headers

Use this when reading the browser doesn't work, for example on a server without a browser. You copy the request headers your browser sends to music.youtube.com once. The importer keeps only the cookie and account headers from them and stores those securely (see [section 3](#3-how-your-sign-in-is-protected)).

**Copy the headers:**

1. Open **https://music.youtube.com** in Firefox or Chrome, signed in to the right account.
2. Open the developer tools (**F12**) and go to the **Network** tab.
3. Type **`browse`** in the filter box, then reload the page (or click *Library*).
4. Click a **POST** request named `browse?…` with status **200**.
5. Copy its request headers:
   - **Firefox:** right-click the request, then **Copy Value → Copy Request Headers**.
   - **Chrome / Edge / Brave:** in the **Headers** tab, under **Request Headers**, select everything from `accept: */*` to the end of that section and copy it.

The text must contain a `cookie:` line that includes `__Secure-3PAPISID`. If it doesn't, try another `browse` request.

**In the interface:** **Sign in…**, open *Or paste the request headers by hand*, paste, and click **Sign in**. The text is masked; tick *Show what I pasted* to see it. If no keychain is available, you also choose a passphrase.

**From the terminal:**

```bash
python ytmusic_import.py login --paste     # paste, then Ctrl-D; nothing is echoed

# straight from the clipboard (Wayland / X11 / macOS)
wl-paste | python ytmusic_import.py login
xclip -o -selection clipboard | python ytmusic_import.py login
pbpaste | python ytmusic_import.py login

# from a file, for example a browser.json from `ytmusicapi browser`;
# --delete-file overwrites and deletes that file once the sign-in is safely stored
python ytmusic_import.py login --from-file browser.json --delete-file

# choose where it is stored (default: keychain if available, otherwise encrypted file)
python ytmusic_import.py login --paste --store file
```

The importer checks the headers with YouTube Music before saving anything, and shows which account it sees.

### Checking and signing out

```bash
python ytmusic_import.py account   # where it is stored + which account YouTube Music sees
python ytmusic_import.py logout    # forget the sign-in (and delete any stored copy)
```

In the interface, use **Check** and **Sign out** in the account card.

**One sign-in is shared by the CLI and the interface.** Sign in from either, then use both.

### How long it lasts

- **Browser sign-in:** as long as you stay signed in to YouTube in that browser. Nothing to renew.
- **Pasted headers:** as long as the browser session you copied them from stays signed in, usually for months. When it expires, an import stops with *"Your YouTube Music sign-in stopped working"*. Nothing is lost. In the interface, click **Sign in again**, then **Resume**; if you use the encrypted file, the passphrase you already entered is reused, so you don't type it twice. From the terminal, run `login` again, then the same command as before.
- To revoke a session from anywhere, go to your Google Account → **Security → Your devices** and sign out that browser.

---

## 3. How your sign-in is protected

The YouTube cookie is as powerful as your Google login inside that browser session. It is treated accordingly:

| | |
|---|---|
| **Browser sign-in: nothing stored** | Only the browser's name, profile and account number are saved (`signin.json`, readable only by you). The cookies are read when needed, only those that music.youtube.com would receive are kept, and only in memory. Choosing it deletes any stored copy of pasted headers. |
| **Minimal data** | Only `cookie`, `x-goog-authuser`, `x-goog-pageid` and `user-agent` are kept. Everything else is dropped. The `authorization` hash is recomputed for every request and never stored. |
| **System keychain (default)** | Stored through `keyring`: Secret Service (KWallet / GNOME Keyring), macOS Keychain or Windows Credential Manager. It is encrypted at rest by your OS and unlocked with your user session. |
| **Encrypted file (fallback)** | `credentials.enc` in your config folder, encrypted with **AES-256-GCM**. The key is derived from your passphrase with **scrypt** (N=2¹⁷, r=8, p=1). The file and folder are readable only by you (`0600` / `0700`), and any tampering is detected. The passphrase needs at least 10 characters and is never stored. You enter it when you start a command (CLI) or with **Unlock…** (interface); the interface keeps it in memory until it quits, so signing in again doesn't ask for it twice. |
| **Never next to your lists** | No `browser.json` sits next to your lists, so it can't end up in a backup, a zip or a git commit by accident. Saving to one store deletes any copy in the other, and plain-text files are overwritten before being deleted. |
| **Memory only while running** | The interface loads the sign-in into the importer's memory. It is **never sent to the web page**, and secrets are scrubbed from logs and error messages. |
| **Local interface locked down** | See below. |
| **Spreadsheet-safe files** | Text from YouTube or Spotify that looks like a spreadsheet formula (starting with `=`, `+`, `-` or `@`) gets an apostrophe in front of it in the CSV files the importer writes, so opening them can't run anything. |

**How the local interface is locked down:**

- It listens on `127.0.0.1` only and checks the `Host` header, which blocks DNS rebinding.
- It opens with a **single-use link**. The token is exchanged for an `HttpOnly`, `SameSite=Strict` session cookie, and a new single-use link is printed for any other browser.
- Every request that changes something must come from the page itself: the `Origin`, `Sec-Fetch-Site` and a custom header are all checked, before the request body is even read.
- Pages are served with a strict Content-Security-Policy (no inline scripts, no framing), `X-Frame-Options: DENY` and `no-referrer`.

### Why not "Sign in with Google" (OAuth)?

ytmusicapi does support OAuth. However, it requires **you to create your own Google Cloud project**, enable the YouTube Data API, configure a consent screen and create an OAuth client. You then have to keep the client secret and the refresh token safe as well. YouTube Music has also restricted OAuth clients at times.

That is more work, and more secrets to protect, for no real security gain in a personal tool. Reading the browser's own sign-in is simpler and stores nothing at all.

Found a security problem? Please report it privately: see [`SECURITY.md`](SECURITY.md).

---

## 4. Preparing your song list

Any of these work. The importer recognizes the type from the extension and the content.

| Kind | Extensions | Notes |
|---|---|---|
| Text | `.txt`, `.text` | one `Artist - Title` per line |
| Markdown | `.md`, `.markdown` | list items (`-`, `*`, `1.`, `- [ ]`) and tables with *Artist* and *Title* columns |
| Table | `.csv`, `.tsv`, or a `.txt` that is really a table | comma, semicolon or tab separated, with a header row |
| Playlist | `.m3u`, `.m3u8`, `.xspf` | from VLC, foobar2000, Strawberry, your phone… |

Text encodings are detected: UTF-8, UTF-16 (the Apple Music export) and older Windows files all work.

### Text and Markdown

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

In Markdown you can write notes around your list:

```markdown
# Road trip
Songs for the drive, in order.

1. **Queen** - Bohemian Rhapsody
2. [Daft Punk - Get Lucky](https://music.youtube.com/watch?v=…)
- [ ] Massive Attack – Teardrop

| Artist | Title |
|---|---|
| Blur | Song 2 |
```

When a Markdown file has list items, only the list items, table rows and quotes are read; the other lines are treated as notes. Links and bold/italic are ignored. A Markdown file without list items is read line by line, like a text file.

### Tables (CSV, TSV)

The first row must name a title column and an artist column. These names are recognized (case-insensitive):

| Title column | Artist column |
|---|---|
| `title`, `track name`, `track`, `song`, `name`, `song name`, `song title`, `track title` | `artist`, `artist name(s)`, `artists`, `artist name`, `artist(s)`, `performer`, `creator` |

That covers, without any conversion:

- **Exportify** (Spotify playlists), **TuneMyMusic** and **Soundiiz** CSV exports;
- the **Apple Music** app's *File → Library → Export Playlist…* text file;
- most spreadsheets saved as CSV.

```bash
python ytmusic_import.py all liked_songs.csv --name "Liked songs"
```

### From Spotify

Spotify lets you download your own data, including every playlist and your liked songs. The importer turns that download into one song list per playlist:

1. On [spotify.com → Account → Privacy settings](https://www.spotify.com/account/privacy/), under **Download your data**, tick **Account data** and request it. Spotify emails you a link, usually within a few days.
2. Download the zip (no need to unpack it).
3. In the interface: **Change → From Spotify…** (or drop the zip onto the window), tick the playlists you want, and click **Create song lists**.
   From the terminal:

   ```bash
   python ytmusic_import.py convert my_spotify_data.zip --list         # see what's inside
   python ytmusic_import.py convert my_spotify_data.zip -o ~/playlists  # asks which ones (Enter = all)
   python ytmusic_import.py convert my_spotify_data.zip --only "Road trip" --only "Gym"
   ```

Each playlist becomes a CSV file named after it (`Road trip.csv`), with your saved songs in `Liked songs.csv`. CSV is used because Spotify titles often contain ` - ` ("Bohemian Rhapsody - Remastered 2011"). Podcast episodes are left out. Local files are kept when the export names their artist and title. Converting the same export again doesn't create duplicates.

Only the file you choose is read: nothing is fetched from Spotify, which keeps this within Spotify's terms. The *Extended streaming history* package has no playlists, so make sure you request **Account data**.

### Playlists (M3U, XSPF)

For M3U, the `#EXTINF` line of each entry is used (`#EXTINF:215,Artist - Title`). Without it, the file name is used: `Artist - Title.mp3` and `01 - Artist - Title.flac` both work. For XSPF, each track's *creator* and *title*.

---

## 5. Using the web interface

```bash
python ytmusic_import.py                     # no command = interface
python ytmusic_import.py road_trip.md         # interface, with that list open
python ytmusic_import.py gui --port 9000 --no-browser ~/Music/rock.txt
```

It starts a small server on `127.0.0.1` (port 8765, or a free one if that is taken) and opens your browser with a **single-use link**. Without a list, it opens the last one you used, or the only song list in the current folder.

- To open it in another browser, use the fresh link printed in the terminal.
- Stop it with **Ctrl+C**. It also exits by itself two minutes after the last tab is closed, but never while a job is running.

**Left column**
- **Song list:** the list you are working on and how many songs it has. *Open a file…* picks a file from anywhere (or **drop it onto the window**); it is saved next to your current list. *Change* shows the lists in the same folder and the recent ones, or lets you type a path, start a new empty list, or create lists from your Spotify data (*From Spotify…*). *Edit* edits text and Markdown lists in the page, and *Open folder* opens the list's folder in your file manager.
- **YouTube Music account:** who you are signed in as and how, with *Sign in…*, *Unlock…*, *Check* and *Sign out*.
- **Playlist:** name (the list's file name by default), description and visibility of the new playlist, or the link of an existing one. Once the playlist exists, the song list stays linked to it, and *Open playlist ↗* opens it on YouTube Music.
- **Run:** *Search + add*, or the two steps (*1 · Search*, *2 · Add*) separately. *Stop* stops cleanly and keeps everything done so far. *Export links* writes `links.txt` (see [section 8](#8-files-and-folders)). Options: also add matches marked review, search bad and not-found songs again, and how many searches run in parallel.

**Main area**
- **Progress bar:** done/total, songs per second and time left.
- **Counters** (*All, Needs review, Ready, In playlist, Safe, Good…*): each one is a filter you can click. You can also type in the filter box (or press `/`).
- **Table:** stays fast even with very long lists. **Ctrl/Shift+click** selects several songs, which you can then *Accept*, *Exclude* or *Search again* in one go.
- **Log:** at the bottom (press `L`).

**Review panel:** click a song, or click *Review doubtful* to go through all the doubtful ones in turn.
- Each saved result shows its cover, album, duration and score.
- **▶** plays it inside the panel. **Use** picks it (→ manual) and moves on to the next song.
- Search with your own words (*Search*), or paste any YouTube / YouTube Music link or video ID (*Use link*).
- **◀** / **▶** at the top go to the previous / next song.
- **Accept** the current match, **Exclude** it (never add), or **Search again** on the next run.

**Keyboard shortcuts:** click **Shortcuts** at the top right, or press `?`.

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
Exec=/home/you/ytmusic-importer/.venv/bin/python /home/you/ytmusic-importer/ytmusic_import.py gui
Path=/home/you/Music
Icon=multimedia-audio-player
Terminal=false
Categories=AudioVideo;Audio;
```

---

## 6. Using the command line

```bash
python ytmusic_import.py <command> [song list] [options]
python ytmusic_import.py <command> --help         # options of one command
```

The song list can be any file from [section 4](#4-preparing-your-song-list), or a folder. Without one, the importer uses the only song list in the current folder (or `list.txt` if there are several). Each list keeps its own progress, so **one list = one playlist**:

```bash
python ytmusic_import.py all rock.txt
python ytmusic_import.py all jazz.md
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
| `links` | Write `links.txt` in the list's progress folder (every found song except excluded ones). |
| `status` | Summary: sign-in, playlist, counts per verdict, how many are added. |
| `convert` | Turn a Spotify data export into song lists (see [section 4](#from-spotify)). |

### Options

| Option | Commands | Meaning |
|---|---|---|
| `-w, --workers n` | `search`, `all` | Searches in parallel, 1–8 (default 3). Use `1` to be extra gentle. |
| `--delay seconds` | `search`, `all` | Minimum pause between two requests across all workers (default 0.35). It grows automatically on HTTP 429. |
| `--redo bad,not_found` | `search`, `all` | Search songs with these verdicts again. |
| `--name name` | `add`, `all` | Name of the new playlist (default: asked, suggesting the list's file name; the file name when not run in a terminal). |
| `--description text` | `add`, `all` | Description of the new playlist. |
| `--privacy private\|unlisted\|public` | `add`, `all` | Visibility of the new playlist (default private). |
| `--playlist id_or_link` | `add`, `all` | Add to an existing playlist instead of creating one. |
| `--include-review` | `add`, `all` | Also add matches marked review. |
| `--browser name`, `--profile`, `--account n` | `login` | Use a browser's sign-in (see [section 2](#recommended-use-your-browsers-sign-in)). |
| `--paste`, `--from-file file`, `--delete-file`, `--store` | `login` | Paste or import request headers (see [section 2](#alternative-paste-the-request-headers)). |
| `--port port`, `--no-browser` | `gui` | Port of the local server, and whether to open the browser. |
| `-o, --out folder`, `--only name`, `--list` | `convert` | Where to write the lists, which playlists, or only show them. |

If your sign-in is in the encrypted file, commands that talk to YouTube Music ask for the passphrase first.

### Typical session

```bash
python ytmusic_import.py login --browser firefox      # once
python ytmusic_import.py search my_mix.txt             # 1. find everything
python ytmusic_import.py review my_mix.txt             # 2. fix the doubtful ones
python ytmusic_import.py add my_mix.txt                # 3. create the playlist "My mix" and fill it
```

Or all at once, unattended:

```bash
python ytmusic_import.py all liked.csv --name "Old Spotify likes" --description "Imported"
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

You can also edit the list between runs (add, remove or reorder lines): only new songs are searched. If the sign-in stops working in the middle, the importer first tries your browser's current sign-in by itself; otherwise sign in again and run the same command.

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

**Next to each song list,** in a folder with the same name plus `.ytmusic` (for example `rock.txt` → `rock.txt.ytmusic/`). It is created on the first search, and moving the list together with its folder keeps the progress:

| File | What it is |
|---|---|
| `state.json` | The real state: every song, its verdict, the chosen match, the alternatives, whether it is added, and the playlist ID. Written atomically. |
| `results.csv` | Readable export of the same data, for spreadsheets. It is regenerated on every save, so editing it has no effect. |
| `links.txt` | One `https://music.youtube.com/watch?v=…` link per line (`links` / *Export links*). |

**In your config folder:** `~/.config/ytmusic-import/` on Linux, `%APPDATA%\ytmusic-import\` on Windows, `~/Library/Application Support/ytmusic-import/` on macOS. You can override it with the `YTMI_CONFIG_DIR` environment variable.

| File | What it is |
|---|---|
| `gui.json` | Interface preferences: recent song lists and options. No secrets. |
| `signin.json` | Only with the browser sign-in: which browser, profile and account. No secrets. |
| `credentials.enc` | Only if you pasted headers and use the encrypted-file storage. |

**Coming from the original script:** `browser.json` is **no longer used**. Either sign in with your browser (and delete it), or import it once, which also deletes it securely:
`python ytmusic_import.py login --from-file browser.json --delete-file`

---

## 9. Troubleshooting

**"Not signed in" / "Your YouTube Music sign-in stopped working" / HTTP 401 or 403**
The session expired, for example because you signed out of YouTube in that browser. With the browser sign-in, sign in to music.youtube.com in that browser again. With pasted headers, click **Sign in again** (or run `login`), then **Resume**. Progress is never lost ([section 2](#how-long-it-lasts)).

**"You don't seem to be signed in to YouTube in Firefox"**
Open music.youtube.com in that browser and sign in. If you use several profiles, pass the right one with `--profile`. If the browser is open, its cookies may not be written to disk yet: wait a few seconds, or close the browser, and try again.

**"…cookies are encrypted and could not be decrypted"**
On Linux, unlock your keyring and try again. On Windows, Chrome and Edge don't let other programs read their cookies: use Firefox, or paste the headers.

**"Several song lists here"**
The folder has more than one song list: name the file, for example `python ytmusic_import.py search rock.txt`.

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
Reading a playlist sometimes trips a parser bug in ytmusicapi. The importer then relies on its own state, which never adds the same song twice from one song list.

**A song was matched to the wrong version**
1. Fix it in the interface or with `review`: pick another result, search with other words, or paste the exact link.
2. Run *Add* again.
3. If the wrong version was already added, remove it in YouTube Music yourself. The importer never deletes anything from your playlists.

**I want to start over**
Delete the list's `.ytmusic` folder, or copy the list to a new file name.

---

## 10. Project layout and development

```
ytmusic_import.py        entry point when run from a clone (installed: the ytmusic-import command)
pyproject.toml           package definition (pipx / pip install)
CHANGELOG.md             what changed in each release
ytmi/cli.py              command line, terminal review, login/logout/account
ytmi/credentials.py      the sign-in: browser choice, keychain or encrypted file
ytmi/browsers.py         reading the YouTube cookies from a browser (via yt-dlp)
ytmi/importer.py         parallel search with rate limiting, playlist creation, adding
ytmi/matching.py         text normalization and scoring
ytmi/project.py          state.json / results.csv (batched saves, change notifications)
ytmi/convert.py          Spotify data export → song lists
ytmi/songs.py            reading song lists (text, Markdown, CSV/TSV, M3U, XSPF), atomic writes
ytmi/constants.py        thresholds, delays, file names, verdicts, junk words
ytmi/server.py           local web server: JSON API + live updates (Server-Sent Events)
ytmi/static/             the interface: index.html, app.css, app.js (no build step)
tests/                   tests with a fake YouTube Music, an in-memory keychain and a made-up browser profile
.github/workflows/       runs the tests on GitHub on every push (Linux, Windows, macOS)
```

Run the tests. They need no network or account, and they never touch your real keychain, browsers or config folder:

```bash
python -m unittest discover -s tests -v
```

GitHub runs the same tests, plus a check that the package installs, on every push and pull request (the *Actions* tab).

`tests/data/golden_scores.json` holds 400 scores recorded from the previous version, so any change to the matching shows up as a failing test.

---

## 11. License

Copyright (C) 2026 Fridgepacah

This program is free software: you can redistribute it and/or modify it under the terms of the **GNU General Public License version 3** as published by the Free Software Foundation, or (at your option) any later version. It is distributed in the hope that it will be useful, but **without any warranty**; see the [`LICENSE`](LICENSE) file for the full text.

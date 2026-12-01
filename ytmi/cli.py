"""Command line interface."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from . import constants as C
from . import credentials
from .constants import (label, ADDABLE, BAD, NEEDS_REVIEW, NOT_FOUND, REVIEW, SKIPPED,
                        VERDICT_ORDER, playlist_url, watch_url)
from .browsers import BROWSERS
from .credentials import CredentialError
from .importer import AuthError, Importer, find_accounts
from .matching import parse_playlist_id, parse_video_id
from .project import Project
from .songs import (SONG_FILE_TYPES, LogFn, atomic_write_text, pick_song_file, pretty_name,
                    print_log, project_dir, read_song_file)

# ============================================================
# Export / reports
# ============================================================


def export_links(project: Project, songs: list[dict] | None = None,
                 include_all: bool = True, log: LogFn = print_log) -> Path:
    """
    Writes links.txt in the list's progress folder: every song found, except
    the ones excluded by hand (or only the addable ones with include_all=False).
    """
    output = project.workdir / C.LINKS_FILE
    seen: dict[str, None] = {}
    for rec in project.snapshot(songs):
        vid = (rec.get("match") or {}).get("video_id")
        if not vid or rec["verdict"] == SKIPPED:
            continue
        if not include_all and rec["verdict"] not in ADDABLE:
            continue
        seen.setdefault(vid)
    atomic_write_text(output, "".join(watch_url(v) + "\n" for v in seen))
    log(f"Wrote {output} ({len(seen)} links)")
    return output


def print_review_list(project: Project, songs: list[dict] | None = None) -> None:
    records = [r for r in project.snapshot(songs)
               if r["verdict"] in NEEDS_REVIEW and not r["added"]]
    for verdict in (REVIEW, BAD, NOT_FOUND):
        items = [r for r in records if r["verdict"] == verdict]
        print()
        print("=" * 60)
        print(f"{label(verdict)}: {len(items)} songs")
        print("=" * 60)
        if not items:
            print(f"No songs marked {label(verdict).lower()}.")
        for r in items:
            print()
            print(f"[line {r['line']}] {r['artist']} - {r['title']}")
            m = r.get("match")
            if m:
                print(f"    found: {m['title']} - {m['artist']}")
                print(f"    score: {r['score']}")
                print(f"    {watch_url(m['video_id'])}")
    if records:
        print()
        print(f"Tip: run '{C.command()} review' to fix them one by one "
              "(or use the web interface).")


def print_status(project: Project, songs: list[dict] | None = None,
                 list_path: Path | None = None) -> None:
    c = project.counts(songs)
    pl = project.playlist
    print()
    print("=" * 60)
    print("Status")
    print("=" * 60)
    if list_path:
        print(f"Song list: {list_path.resolve()}")
    print(f"Progress:  {project.workdir.resolve()}")
    print(f"Playlist:  {pl['name']}  {playlist_url(pl['id'])}" if pl["id"]
          else "Playlist:  not created yet")
    print(f"Songs:     {c['total']}")
    for verdict in VERDICT_ORDER:
        if c[verdict]:
            print(f"  {label(verdict) + ':':<11}{c[verdict]}")
    print(f"Added:     {c['added']}")
    print(f"Sign-in:   {credentials.describe(credentials.stored_in())}")


# ============================================================
# Interactive review (terminal)
# ============================================================

def interactive_review(importer: Importer, songs: list[dict] | None = None,
                       include: set[str] | None = None) -> None:
    project = importer.project
    include = include or NEEDS_REVIEW
    keys = [r["key"] for r in project.snapshot(songs)
            if r["verdict"] in include and not r["added"]]

    if not keys:
        print("Nothing to review.")
        return

    print()
    print(f"{len(keys)} songs to review.")
    print("Keys: 1-9 = use that result | a = accept the current match | x = exclude | "
          "u = paste a link/ID | s = search with your own query | r = search again later | "
          "Enter = skip | q = quit")

    for n, key in enumerate(keys, 1):
        while True:
            rec = project.get(key)
            print()
            print("-" * 60)
            print(f"({n}/{len(keys)}) line {rec['line']}: "
                  f"{rec['artist']} - {rec['title']}   [{label(rec['verdict']).lower()}]")
            m = rec.get("match")
            if m:
                print(f"  current: {m['title']} - {m['artist']}  "
                      f"(score {rec['score']})  {watch_url(m['video_id'])}")
            if not rec["alternatives"]:
                print("  (no saved results: press s to search, u to paste a link)")
            for i, alt in enumerate(rec["alternatives"][:9], 1):
                extra = f" · {alt['album']}" if alt.get("album") else ""
                extra += f" · {alt['duration']}" if alt.get("duration") else ""
                print(f"  {i}) [{alt['score']}] {alt['title']} - {alt['artist']}{extra}")
                print(f"     {watch_url(alt['video_id'])}")

            try:
                choice = input("> ").strip().lower()
            except EOFError:
                choice = "q"

            if choice == "":
                break
            if choice == "q":
                project.save()
                print("Review stopped, changes saved.")
                return
            if choice.isdigit() and 1 <= int(choice) <= len(rec["alternatives"][:9]):
                project.choose(key, rec["alternatives"][int(choice) - 1])
                print("  -> picked by hand")
                break
            if choice == "a" and m:
                project.accept(key)
                print("  -> accepted")
                break
            if choice == "x":
                project.reject(key)
                print("  -> excluded (never added)")
                break
            if choice == "r":
                project.reset(key)
                print("  -> queued: it will be searched again")
                break
            if choice == "u":
                vid = parse_video_id(input("  link or video ID: "))
                if not vid:
                    print("  not a valid link")
                    continue
                project.choose(key, importer.lookup_video(vid))
                print("  -> set by hand")
                break
            if choice == "s":
                query = input("  query: ").strip()
                if not query:
                    continue
                try:
                    cands = importer.search_custom(rec["title"], rec["artist"], query)
                except Exception as e:
                    print(f"  error: {e}")
                    continue
                project.set_alternatives(key, cands[:9])
                continue
            print("  unknown key")

        project.save()

    print()
    print("Review finished.")


# ============================================================
# Sign-in
# ============================================================

def read_hidden_block(prompt: str) -> str:
    """
    Reads pasted text until Ctrl-D without echoing it on screen. The terminal
    is put in non-canonical mode, because canonical mode cuts lines longer
    than 4095 characters (and cookie lines can be that long).
    """
    print(prompt, flush=True)
    if not sys.stdin.isatty():
        return sys.stdin.read()
    try:
        import termios
    except ImportError:          # Windows: no echo control
        return sys.stdin.read()

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] &= ~(termios.ECHO | termios.ICANON)
    new[6][termios.VMIN] = 1
    new[6][termios.VTIME] = 0
    chunks: list[bytes] = []
    total = 0
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, new)
        while True:
            data = os.read(fd, 65536)
            if not data:
                break
            end = data.find(b"\x04")          # Ctrl-D
            if end >= 0:
                chunks.append(data[:end])
                break
            chunks.append(data)
            total += len(data)
            print(f"\r  received {total} characters (hidden) — press Ctrl-D when done ",
                  end="", flush=True)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print()
    return b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def ask_new_passphrase() -> str:
    print("No system keychain is available, so the sign-in will be stored in an")
    print(f"encrypted file ({credentials.enc_path()}).")
    print(f"Choose a passphrase (at least {credentials.MIN_PASSPHRASE} characters). "
          "You will need it every time the importer starts.")
    while True:
        first = getpass.getpass("New passphrase: ")
        if len(first) < credentials.MIN_PASSPHRASE:
            print(f"Too short: at least {credentials.MIN_PASSPHRASE} characters.")
            continue
        if getpass.getpass("Repeat passphrase: ") != first:
            print("The passphrases do not match.")
            continue
        return first


def load_auth() -> dict:
    """Stored sign-in; asks for the passphrase if it is in the encrypted file."""
    try:
        return credentials.load()
    except credentials.Locked:
        if not sys.stdin.isatty():
            raise CredentialError("The sign-in is in the encrypted file and needs a passphrase: "
                                  "run this command in a terminal.") from None
        for _ in range(3):
            try:
                return credentials.load(getpass.getpass("Passphrase: "))
            except credentials.Locked as e:
                print(e)
        raise CredentialError("Too many wrong passphrases.") from None


def reload_browser_auth() -> dict | None:
    """Fresh cookies when signed in with a browser (used when a sign-in expires)."""
    if credentials.stored_in() != "browser":
        return None
    try:
        return credentials.load()
    except CredentialError:
        return None


def choose(prompt: str, options: list[str]) -> int:
    """Numbered menu; returns the chosen index."""
    for i, text in enumerate(options, 1):
        print(f"  {i}) {text}")
    while True:
        answer = input(f"{prompt} [1-{len(options)}]: ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print("Type one of the numbers.")


def login_with_browser(browser: str, profile: str = "", account: str | None = None) -> int:
    from .browsers import headers_from_browser, label
    print(f"Reading your YouTube sign-in from {label(browser)}...")
    try:
        base = credentials.full_headers(headers_from_browser(browser, profile))
        accounts = find_accounts(base)
    except (CredentialError, AuthError, RuntimeError) as e:
        print(f"Error: {e}")
        return 1
    if account is not None:
        picked = next((a for a in accounts if a["authuser"] == str(account)), None)
        if picked is None:
            print(f"Error: there is no account number {account} in {label(browser)}.")
            return 1
    elif len(accounts) == 1 or not sys.stdin.isatty():
        picked = accounts[0]
    else:
        print(f"{label(browser)} is signed in to several Google accounts:")
        picked = accounts[choose("Which one should own the playlists?",
                                 [f"{a['name'] or 'account'} {a['handle']}".strip() for a in accounts])]
    credentials.save_browser(browser, profile, picked["authuser"])
    who = picked["name"] or "your account"
    print(f"Signed in as {who}{' (' + picked['handle'] + ')' if picked['handle'] else ''}.")
    print(f"Nothing was stored: the importer reads the sign-in from {label(browser)} each time,")
    print(f"so it keeps working as long as you stay signed in to YouTube in {label(browser)}.")
    return 0


def ask_passphrase_for_file() -> str:
    """Reuses the current passphrase when replacing the encrypted file, else asks for a new one."""
    if credentials.enc_path().exists() and sys.stdin.isatty():
        current = getpass.getpass("Current passphrase (Enter to choose a new one): ")
        if current:
            try:
                credentials.load(current)
                return current
            except credentials.Locked:
                print("That is not the current passphrase: choose a new one.")
    return ask_new_passphrase()


def cmd_login(args) -> int:
    from . import browsers
    if args.browser:
        return login_with_browser(args.browser, args.profile or "", args.account)
    if not args.from_file and not args.paste and sys.stdin.isatty():
        found = browsers.installed() if browsers.available() else []
        if found:
            print("How do you want to sign in to YouTube Music?")
            options = [f"Use my {browsers.label(b)} sign-in (recommended, nothing is stored)"
                       for b in found] + ["Paste request headers copied from the browser"]
            picked = choose("Choose", options)
            if picked < len(found):
                return login_with_browser(found[picked], args.profile or "", args.account)

    if args.from_file:
        source = Path(args.from_file).expanduser()
        try:
            raw = source.read_text(encoding="utf-8")
        except OSError as e:
            print(f"Error: {e}")
            return 1
    else:
        print("Sign in to YouTube Music")
        print("  1. Open https://music.youtube.com in your browser and sign in.")
        print("  2. Open the developer tools (F12) -> Network, type 'browse' in the filter,")
        print("     reload the page and click a POST 'browse?...' request with status 200.")
        print("  3. Copy its request headers (Firefox: right-click -> Copy Value -> Copy")
        print("     Request Headers; Chrome: Headers -> Request Headers, select all, copy).")
        raw = read_hidden_block("Paste them here (nothing is shown), then press Ctrl-D:")

    try:
        headers = credentials.parse_headers(raw)
    except CredentialError as e:
        print(f"Error: {e}")
        return 1
    finally:
        raw = ""

    print("Checking the sign-in with YouTube Music...")
    try:
        Importer(None, credentials.full_headers(headers)).connect(verify=True, strict=True)
    except (AuthError, RuntimeError) as e:
        print(f"Error: {e}")
        return 1

    store = args.store
    if store == "auto":
        store = "keychain" if credentials.keychain_available() else "file"
    passphrase = ask_passphrase_for_file() if store == "file" else None
    try:
        where = credentials.save(headers, store=store, passphrase=passphrase)
    except CredentialError as e:
        print(f"Error: {e}")
        return 1
    print(f"Signed in. Stored in the {credentials.describe(where)}.")

    if args.from_file:
        delete = args.delete_file
        if not delete and sys.stdin.isatty():
            answer = input(f"{source} holds your sign-in in plain text. Delete it now? [Y/n] ")
            delete = answer.strip().lower() in ("", "y", "yes")
        if delete:
            credentials.secure_delete(source)
            print(f"Deleted {source}.")
        else:
            print(f"Warning: {source} still holds your sign-in in plain text: delete it.")
    return 0


def cmd_logout(args) -> int:
    removed = credentials.delete()
    if removed:
        print("Signed out: the stored sign-in was deleted from the "
              + " and ".join(credentials.describe(r) for r in removed) + ".")
        if "browser" not in removed:
            print("To also invalidate the session itself, sign out of YouTube in the browser "
                  "you copied the headers from.")
    else:
        print("Nothing to delete: not signed in.")
    return 0


def cmd_account(args) -> int:
    where = credentials.stored_in()
    print(f"Sign-in:           {credentials.describe(where)}")
    print(f"System keychain:   {'available' if credentials.keychain_available() else 'not available'}")
    if not where:
        print(f"Run '{C.command()} login' to sign in.")
        return 1
    try:
        Importer(None, load_auth()).connect(verify=True)
    except (CredentialError, AuthError, RuntimeError) as e:
        print(f"Error: {e}")
        return 1
    return 0


# ============================================================
# Main
# ============================================================

def ask_playlist_details(default_name: str = "") -> tuple[str, str]:
    print()
    print("=" * 60)
    print("Playlist")
    print("=" * 60)
    while True:
        hint = f" [{default_name}]" if default_name else ""
        name = input(f"Playlist name{hint}: ").strip() or default_name
        if name:
            break
        print("The playlist name cannot be empty.")
    description = input("Playlist description (optional): ").strip()
    return name, description


def cmd_convert(args) -> int:
    from .convert import ExportError, read_export, write_lists
    try:
        playlists = read_export(args.export)
    except (OSError, ExportError) as e:
        print(f"Error: {e}")
        return 1
    print(f"Playlists in {args.export.name}:")
    for i, pl in enumerate(playlists, 1):
        extra = f", {pl.skipped} podcasts or unreadable entries left out" if pl.skipped else ""
        print(f"  {i:>3}) {pl.name} ({len(pl.tracks)} songs{extra})")
    if args.list:
        return 0

    if args.only:
        wanted = {n.strip().lower() for n in args.only}
        chosen = [pl for pl in playlists if pl.name.lower() in wanted]
        missing = wanted - {pl.name.lower() for pl in chosen}
        if missing:
            print(f"Error: no playlist named {', '.join(sorted(missing))}.")
            return 1
    elif len(playlists) > 1 and sys.stdin.isatty():
        answer = input("Which ones? Numbers like 1,3,5-8, or Enter for all: ").strip()
        chosen = playlists if not answer else []
        try:
            for part in filter(None, (p.strip() for p in answer.split(","))):
                lo, _, hi = part.partition("-")
                for n in range(int(lo), int(hi or lo) + 1):
                    chosen.append(playlists[n - 1])
        except (ValueError, IndexError):
            print("Error: use numbers from the list, like 1,3,5-8.")
            return 1
    else:
        chosen = playlists

    try:
        written = write_lists(chosen, args.out)
    except OSError as e:
        print(f"Error writing the lists: {e}")
        return 1
    print(f"\nWrote {len(written)} song lists:")
    for path in written:
        print(f"  {path}")
    if written:
        print(f"\nNext: {C.command()} \"{written[0]}\"")
    return 0


def resolve_list(arg: Path | None) -> tuple[Path | None, str]:
    """The song list to use: the given file, or the only list in the given/current folder."""
    target = Path(arg).expanduser() if arg else Path(".")
    if target.is_dir():
        found, candidates = pick_song_file(target)
        if found:
            return found, ""
        if candidates:
            names = "\n  ".join(str(c) for c in candidates)
            return None, f"Several song lists here: say which one, e.g.\n  {names}"
        kinds = ", ".join(sorted(SONG_FILE_TYPES))
        return None, f"No song list in {target.resolve()} ({kinds})."
    if not target.exists():
        return None, f"{target} not found."
    return target, ""


def build_parser() -> argparse.ArgumentParser:
    project = argparse.ArgumentParser(add_help=False)
    project.add_argument("list", nargs="?", type=Path, default=None,
                         help="the song list: .txt, .md, .csv, .tsv, .m3u, .m3u8 or .xspf "
                              "(default: the only song list in the current folder)")

    speed = argparse.ArgumentParser(add_help=False)
    speed.add_argument("--workers", "-w", type=int, default=None, metavar="n",
                       help=f"searches in parallel, 1-8 (default: {C.SEARCH_WORKERS})")
    speed.add_argument("--delay", type=float, default=None, metavar="seconds",
                       help=f"minimum pause between two requests in seconds (default: {C.REQUEST_INTERVAL})")
    speed.add_argument("--redo", metavar="verdicts", default="",
                       help="search these verdicts again, e.g. --redo bad,not_found")

    playlist = argparse.ArgumentParser(add_help=False)
    playlist.add_argument("--name", metavar="name", help="name of the new playlist (skips the question)")
    playlist.add_argument("--description", default="", metavar="text", help="description of the new playlist")
    playlist.add_argument("--privacy", choices=C.PRIVACY_CHOICES, default="private", type=str.lower,
                          help="visibility of the new playlist (default: private)")
    playlist.add_argument("--playlist", metavar="id_or_link",
                          help="add to a playlist that already exists instead")
    playlist.add_argument("--include-review", action="store_true",
                          help="also add matches marked review")

    parser = argparse.ArgumentParser(
        prog=C.command(),
        description="Turn a song list into a YouTube Music playlist.",
        epilog="Run without a command (or with just a song list) to open the web interface. "
               "'<command> --help' shows the options of a command.")
    from . import __version__
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")

    gui = sub.add_parser("gui", parents=[project], help="open the web interface (default)")
    gui.add_argument("--port", type=int, default=8765, metavar="port", help="port of the local server (default: 8765)")
    gui.add_argument("--no-browser", action="store_true",
                     help="do not open the browser, just print the link")

    sub.add_parser("search", parents=[project, speed], help="search the songs and save the results")
    sub.add_parser("review", parents=[project], help="go through the doubtful songs (review, bad, not found) by hand")
    sub.add_parser("add", parents=[project, playlist],
                   help="create the playlist if needed and add the safe, good and manual matches")
    sub.add_parser("all", parents=[project, speed, playlist],
                   help="create the playlist, search, then add")
    sub.add_parser("links", parents=[project], help="write a file with the YouTube Music links")
    sub.add_parser("status", parents=[project], help="summary of the import")

    conv = sub.add_parser("convert", help="turn a Spotify data export into song lists",
                          description="Reads the 'Account data' zip from Spotify's 'Download your data' "
                                      "(or a Playlist/YourLibrary .json from it) and writes one song "
                                      "list per playlist.")
    conv.add_argument("export", type=Path, help="the .zip Spotify sent you, a folder unpacked from it, "
                                                "or one of its .json files")
    conv.add_argument("--out", "-o", type=Path, default=Path("."), metavar="folder",
                      help="where to write the lists (default: current folder)")
    conv.add_argument("--only", action="append", default=[], metavar="name",
                      help="only this playlist (repeat for several; default: ask, or all)")
    conv.add_argument("--list", action="store_true", help="only show the playlists, write nothing")

    login = sub.add_parser("login", help="sign in to YouTube Music")
    login.add_argument("--browser", choices=sorted(BROWSERS), metavar="name",
                       help="use the sign-in of this browser: " + ", ".join(sorted(BROWSERS)))
    login.add_argument("--profile", metavar="name_or_path",
                       help="with --browser: the browser profile (default: the one used last)")
    login.add_argument("--account", metavar="n",
                       help="with --browser: which Google account, 0 = first (default: ask)")
    login.add_argument("--paste", action="store_true",
                       help="paste request headers copied from the browser's developer tools")
    login.add_argument("--from-file", metavar="file",
                       help="read the headers (or a ytmusicapi browser.json) from a file")
    login.add_argument("--delete-file", action="store_true",
                       help="with --from-file: securely delete that file afterwards")
    login.add_argument("--store", choices=["auto", "keychain", "file"], default="auto",
                       help="where to keep the sign-in: system keychain or passphrase-"
                            "encrypted file (default: keychain if available)")
    sub.add_parser("logout", help="delete the stored sign-in")
    sub.add_parser("account", help="show where the sign-in is stored and check it")
    return parser


REQUIRED = ("ytmusicapi", "keyring", "cryptography", "yt_dlp")
COMMANDS = {"gui", "search", "review", "add", "all", "links", "status", "login", "logout",
            "account", "convert"}


def missing_packages() -> list[str]:
    import importlib.util
    return [name for name in REQUIRED if importlib.util.find_spec(name) is None]


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # "ytmusic_import.py mylist.md" opens the interface with that list
    if argv and argv[0] not in COMMANDS and not argv[0].startswith("-"):
        argv.insert(0, "gui")
    args = build_parser().parse_args(argv)
    missing = missing_packages()
    if missing:
        print(f"Missing Python packages: {', '.join(missing)}.")
        print("Install them (inside your virtual environment) with:")
        print("    pip install -r requirements.txt")
        return 1
    command = args.command or "gui"

    if command == "login":
        return cmd_login(args)
    if command == "logout":
        return cmd_logout(args)
    if command == "account":
        return cmd_account(args)
    if command == "convert":
        return cmd_convert(args)

    list_arg: Path | None = getattr(args, "list", None)

    if command == "gui":
        from .server import serve
        return serve(list_arg=list_arg, port=getattr(args, "port", 8765),
                     open_browser=not getattr(args, "no_browser", False))

    if getattr(args, "delay", None) is not None:
        C.REQUEST_INTERVAL = max(0.0, args.delay)
    if getattr(args, "workers", None) is not None:
        C.SEARCH_WORKERS = max(1, min(8, args.workers))

    input_path, problem = resolve_list(list_arg)
    if input_path is None:
        print(f"Error: {problem}")
        return 1
    try:
        project = Project(project_dir(input_path))
    except (OSError, ValueError) as e:
        print(f"Error reading the progress of {input_path.name}: {e}")
        return 1
    try:
        songs = read_song_file(input_path).songs
    except (OSError, ValueError) as e:
        print(f"Error: {e}")
        return 1
    print(f"{input_path.name}: {len(songs)} songs")
    if command in ("search", "all") and not songs:
        print("No valid songs in the list.")
        return 1

    if command == "status":
        print_status(project, songs, input_path)
        return 0
    if command == "links":
        export_links(project, songs)
        return 0

    importer = None
    try:
        importer = Importer(project, load_auth())
        importer.connect()

        if command == "review":
            interactive_review(importer, songs)
            print_status(project, songs, input_path)
            return 0

        existing_id = None
        if getattr(args, "playlist", None):
            existing_id = parse_playlist_id(args.playlist)
            if not existing_id:
                print(f"Error: not a valid playlist: {args.playlist}")
                return 1
        default_name = pretty_name(input_path)
        name = getattr(args, "name", None)
        if name is None and not sys.stdin.isatty():
            name = default_name            # unattended: name the playlist after the file
        playlist_kwargs = dict(name=name,
                               description=getattr(args, "description", ""),
                               privacy=getattr(args, "privacy", "private"),
                               ask=lambda: ask_playlist_details(default_name),
                               existing_id=existing_id)

        if command == "all":
            # The playlist is set up before searching, so the questions come
            # first and the rest can run unattended.
            importer.ensure_playlist(**playlist_kwargs)

        def steps():
            if command in ("search", "all"):
                redo = {v.strip().lower().replace(" ", "_") for v in args.redo.split(",") if v.strip()}
                importer.search(songs, redo=redo)
                print_review_list(project, songs)
            if command in ("add", "all"):
                importer.ensure_playlist(**playlist_kwargs)
                importer.add(include_review=args.include_review, songs=songs)

        importer.run_refreshing(steps, reload_browser_auth)

    except KeyboardInterrupt:
        if importer:
            importer.stop_event.set()
        project.save()
        print()
        print("Interrupted. Progress is saved: run the same command again to continue.")
        return 130
    except (CredentialError, AuthError) as e:
        project.save()
        print()
        print(f"Your YouTube Music sign-in stopped working: {e}")
        print(f"Progress is saved. Sign in again ({C.command()} login), "
              "then run the same command to continue.")
        return 1
    except RuntimeError as e:
        print()
        print(f"Error: {e}")
        return 1

    print()
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

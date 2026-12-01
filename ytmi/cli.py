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
from .credentials import CredentialError
from .importer import AuthError, Importer
from .matching import parse_playlist_id, parse_video_id
from .project import Project
from .songs import LogFn, atomic_write_text, load_songs, print_log

# ============================================================
# Export / reports
# ============================================================


def export_links(project: Project, songs: list[dict] | None = None,
                 include_all: bool = True, log: LogFn = print_log) -> Path:
    """
    Writes youtube_music_links.txt: every song found, except the ones excluded
    by hand (or only the addable ones with include_all=False).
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
        print("Tip: run 'python ytmusic_import.py review' to fix them one by one "
              "(or use the web interface).")


def print_status(project: Project, songs: list[dict] | None = None) -> None:
    c = project.counts(songs)
    pl = project.playlist
    print()
    print("=" * 60)
    print("Status")
    print("=" * 60)
    print(f"Folder:    {project.workdir.resolve()}")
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


def cmd_login(args) -> int:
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
    passphrase = ask_new_passphrase() if store == "file" else None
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
        print("To also invalidate the session itself, sign out of YouTube in the browser "
              "you copied the headers from.")
    else:
        print("Nothing to delete: not signed in.")
    return 0


def cmd_account(args) -> int:
    where = credentials.stored_in()
    print(f"Sign-in stored in: {credentials.describe(where)}")
    print(f"System keychain:   {'available' if credentials.keychain_available() else 'not available'}")
    if not where:
        print("Run 'python ytmusic_import.py login' to sign in.")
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

def ask_playlist_details() -> tuple[str, str]:
    print()
    print("=" * 60)
    print("Playlist")
    print("=" * 60)
    while True:
        name = input("Playlist name: ").strip()
        if name:
            break
        print("The playlist name cannot be empty.")
    description = input("Playlist description: ").strip()
    return name, description


def build_parser() -> argparse.ArgumentParser:
    project = argparse.ArgumentParser(add_help=False)
    project.add_argument("--dir", "-d", type=Path, default=None, metavar="folder",
                         help="project folder for state.json/results.csv (default: current folder). "
                              "One folder per playlist.")
    project.add_argument("--input", "-i", type=Path, default=None, metavar="file",
                         help=f"song list, .txt or .csv (default: {C.DEFAULT_INPUT} in the project folder)")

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
        prog="ytmusic_import.py",
        description="Import a list of songs ('Artist - Title' or CSV) into a YouTube Music playlist.",
        epilog="Run without a command to open the web interface. "
               "'<command> --help' shows the options of a command.")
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
    sub.add_parser("links", parents=[project], help=f"write {C.LINKS_FILE}")
    sub.add_parser("status", parents=[project], help="summary of the import")

    login = sub.add_parser("login", help="sign in to YouTube Music (stored securely)")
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


REQUIRED = ("ytmusicapi", "keyring", "cryptography")


def missing_packages() -> list[str]:
    import importlib.util
    return [name for name in REQUIRED if importlib.util.find_spec(name) is None]


def main(argv: list[str] | None = None) -> int:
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

    workdir: Path | None = getattr(args, "dir", None)
    input_arg: Path | None = getattr(args, "input", None)

    if command == "gui":
        from .server import serve
        return serve(workdir=workdir, input_path=input_arg,
                     port=getattr(args, "port", 8765),
                     open_browser=not getattr(args, "no_browser", False))

    if getattr(args, "delay", None) is not None:
        C.REQUEST_INTERVAL = max(0.0, args.delay)
    if getattr(args, "workers", None) is not None:
        C.SEARCH_WORKERS = max(1, min(8, args.workers))

    workdir = workdir or Path(".")
    input_path = input_arg or workdir / C.DEFAULT_INPUT
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        project = Project(workdir)
    except (OSError, ValueError) as e:
        print(f"ERROR reading the state: {e}")
        return 1

    songs = None
    needs_input = command in ("search", "all")
    if needs_input and not input_path.exists():
        print(f"Error: {input_path} not found")
        return 1
    if input_path.exists():
        try:
            songs = load_songs(input_path)
        except (OSError, ValueError) as e:
            print(f"Error: {e}")
            return 1
        print(f"Valid songs in {input_path.name}: {len(songs)}")
        if needs_input and not songs:
            print("No valid songs.")
            return 1

    if command == "status":
        print_status(project, songs)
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
            print_status(project, songs)
            return 0

        existing_id = None
        if getattr(args, "playlist", None):
            existing_id = parse_playlist_id(args.playlist)
            if not existing_id:
                print(f"Error: not a valid playlist: {args.playlist}")
                return 1
        playlist_kwargs = dict(name=getattr(args, "name", None),
                               description=getattr(args, "description", ""),
                               privacy=getattr(args, "privacy", "private"),
                               ask=ask_playlist_details, existing_id=existing_id)

        if command == "all":
            # The playlist is set up before searching, so the questions come
            # first and the rest can run unattended.
            importer.ensure_playlist(**playlist_kwargs)

        if command in ("search", "all"):
            redo = {v.strip().lower().replace(" ", "_") for v in args.redo.split(",") if v.strip()}
            importer.search(songs, redo=redo)
            print_review_list(project, songs)

        if command in ("add", "all"):
            importer.ensure_playlist(**playlist_kwargs)
            importer.add(include_review=args.include_review, songs=songs)

    except KeyboardInterrupt:
        if importer:
            importer.stop_event.set()
        project.save()
        print()
        print("Interrupted. Progress is saved: run the same command again to continue.")
        return 130
    except (CredentialError, AuthError) as e:
        print()
        print(f"Sign-in error: {e}")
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

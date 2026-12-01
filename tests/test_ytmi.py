"""
Tests without network access or a real account: YouTube Music is simulated by
FakeYT, the system keychain by an in-memory backend, and the configuration
folder is a temporary directory. Your real keychain is never touched.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
POSIX = os.name == "posix"      # Unix file permissions only exist on Linux and macOS
sys.path.insert(0, str(ROOT))

import keyring  # noqa: E402
import keyring.backend  # noqa: E402
import keyring.errors  # noqa: E402
from keyring.backends import fail as fail_keyring  # noqa: E402

from ytmi import cli, credentials, matching, songs  # noqa: E402
from ytmi import constants as C  # noqa: E402
from ytmi import importer as importer_mod  # noqa: E402
from ytmi.importer import AuthError, Importer, StopRequested, short  # noqa: E402
from ytmi.project import Project  # noqa: E402

COOKIE = "SID=secret-sid; HSID=h; __Secure-3PAPISID=papisid-value; LOGIN_INFO=x"
RAW_HEADERS = (f"accept: */*\ncookie: {COOKIE}\nx-goog-authuser: 0\n"
               "authorization: SAPISIDHASH 123_abc\nuser-agent: TestAgent/1.0\n")


class MemoryKeyring(keyring.backend.KeyringBackend):
    priority = 10

    def __init__(self):
        super().__init__()
        self.data: dict = {}

    def get_password(self, service, username):
        return self.data.get((service, username))

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def delete_password(self, service, username):
        if (service, username) not in self.data:
            raise keyring.errors.PasswordDeleteError(username)
        del self.data[(service, username)]


_CONFIG = tempfile.TemporaryDirectory()
_ENV = mock.patch.dict(os.environ, {"YTMI_CONFIG_DIR": _CONFIG.name})


def setUpModule():
    _ENV.start()
    keyring.set_keyring(MemoryKeyring())


def tearDownModule():
    _ENV.stop()
    _CONFIG.cleanup()


def use_keychain() -> MemoryKeyring:
    kr = MemoryKeyring()
    keyring.set_keyring(kr)
    credentials.delete()
    return kr


def use_no_keychain() -> None:
    keyring.set_keyring(fail_keyring.Keyring())
    credentials.delete()


def result(title, artists, album="", rtype="song", vid=None):
    return {"title": title, "artists": [{"name": a} for a in artists],
            "album": {"name": album} if album else None, "resultType": rtype,
            "videoId": vid or f"{abs(hash((title, tuple(artists)))) % 10**11:011d}",
            "duration": "3:30",
            "thumbnails": [{"url": "https://x/120", "width": 120},
                           {"url": "https://x/60", "width": 60}]}


class FakeYT:
    """Simulates the ytmusicapi calls the importer makes."""
    fail_queries: dict[str, int] = {}
    auth_fail = False
    calls = 0
    lock = threading.Lock()
    added: list[str] = []
    delay = 0.0
    last_auth: dict = {}
    anonymous = False          # YouTube answers as for a signed-out visitor

    def __init__(self, auth=None):
        if not auth or "__Secure-3PAPISID" not in auth.get("cookie", ""):
            raise Exception("Your cookie is missing the required value __Secure-3PAPISID")
        FakeYT.last_auth = dict(auth)

    def search(self, query, filter=None, limit=10, ignore_spelling=False):
        with FakeYT.lock:
            FakeYT.calls += 1
            left = FakeYT.fail_queries.get(query, 0)
            if left:
                FakeYT.fail_queries[query] = left - 1
        if FakeYT.delay:
            time.sleep(FakeYT.delay)
        if FakeYT.auth_fail:
            raise Exception("HTTP 401: Unauthorized")
        if left:
            raise Exception("Server returned HTTP 500")
        if "nothing" in query.lower():
            return []
        artist, _, title = query.partition(" ")
        return [result(title.title(), [artist.title()]),
                result(title.title() + " (Karaoke Version)", ["Sing King"]),
                result("Other song", ["Someone"])]

    def get_account_info(self):
        if FakeYT.auth_fail:
            raise Exception("HTTP 401: Unauthorized")
        if FakeYT.anonymous:
            raise KeyError("accountName")
        return {"accountName": "Test User", "channelHandle": "@test"}

    def get_library_playlists(self, limit=1):
        return []

    def create_playlist(self, name, description, privacy_status="PRIVATE"):
        assert privacy_status in ("PRIVATE", "UNLISTED", "PUBLIC"), privacy_status
        return "PLfake123456"

    def get_playlist(self, pid, limit=None):
        return {"title": "Fake", "tracks": []}

    def add_playlist_items(self, pid, ids, duplicates=False):
        FakeYT.added.extend(ids)
        return {"status": "STATUS_SUCCEEDED"}

    def get_song(self, vid):
        return {"videoDetails": {"title": "Pasted", "author": "Somebody", "lengthSeconds": "125"}}


def reset_fake():
    FakeYT.fail_queries = {}
    FakeYT.auth_fail = False
    FakeYT.calls = 0
    FakeYT.added = []
    FakeYT.delay = 0.0
    FakeYT.anonymous = False


AUTH = credentials.full_headers(credentials.minimize({"cookie": COOKIE}))
quiet = songs.quiet_log


# ============================================================
# Matching and parsing
# ============================================================

class MatchingTests(unittest.TestCase):

    def test_golden_scores(self):
        """Scores recorded from the previous version: the scoring must not change."""
        cases = json.loads((ROOT / "tests" / "data" / "golden_scores.json").read_text(encoding="utf-8"))
        self.assertGreater(len(cases), 100)
        for wt, wa, rt, ra, album, rtype, expected in cases:
            res = {"title": rt, "artists": [{"name": a} for a in ra],
                   "album": {"name": album} if album else None, "resultType": rtype}
            self.assertEqual(matching.score_result(matching.Wanted(wt, wa), res), expected,
                             (wt, wa, rt, ra, album, rtype))

    def test_basic_scores(self):
        w = matching.Wanted("Get Lucky", "Daft Punk")
        self.assertEqual(matching.score_result(w, result("Get Lucky", ["Daft Punk", "Pharrell"])), 300)
        self.assertLess(matching.score_result(w, result("Get Lucky (Karaoke Version)", ["Daft Punk"])),
                        C.SCORE_GOOD)
        # when the list asks for it, "cover" is not penalized
        w = matching.Wanted("Hurt (Cover)", "Johnny Cash")
        self.assertGreaterEqual(matching.score_result(w, result("Hurt (Cover)", ["Johnny Cash"])),
                                C.SCORE_SAFE)

    def test_rank_and_thumbnail(self):
        ranked = matching.rank("Get Lucky", "Daft Punk",
                               [result("Other", ["X"]), result("Get Lucky", ["Daft Punk"])])
        self.assertEqual(ranked[0]["title"], "Get Lucky")
        self.assertEqual(ranked[0]["thumb"], "https://x/60")

    def test_parse_ids(self):
        vid = "dQw4w9WgXcQ"
        for text in (vid, f"https://music.youtube.com/watch?v={vid}&list=x",
                     f"https://youtu.be/{vid}", f"https://www.youtube.com/shorts/{vid}"):
            self.assertEqual(matching.parse_video_id(text), vid)
        self.assertIsNone(matching.parse_video_id("nope"))
        self.assertEqual(matching.parse_playlist_id(
            "https://music.youtube.com/playlist?list=PLabcdefghij"), "PLabcdefghij")


class SongsTests(unittest.TestCase):

    def test_txt(self):
        text = ("# comment\nQueen - Bohemian Rhapsody\r\n\nAC - DC - Thunderstruck\n"
                "Massive Attack – Teardrop\nno separator\nqueen - bohemian rhapsody\n")
        logs = []
        got = songs.parse_songs(text, log=lambda m, level="info": logs.append(m))
        self.assertEqual([(s["artist"], s["title"], s["line"]) for s in got], [
            ("Queen", "Bohemian Rhapsody", 2), ("AC - DC", "Thunderstruck", 4),
            ("Massive Attack", "Teardrop", 5)])
        self.assertEqual(len(logs), 2)   # line without separator + duplicate

    def test_csv(self):
        text = "\ufeffTrack Name,Artist Name(s),Album\nGet Lucky,Daft Punk,RAM\n,x,\n"
        got = songs.parse_songs(text, "spotify.csv", log=quiet)
        self.assertEqual([(s["artist"], s["title"], s["line"]) for s in got],
                         [("Daft Punk", "Get Lucky", 2)])
        with self.assertRaises(ValueError):
            songs.parse_songs("foo,bar\n1,2\n", "x.csv", log=quiet)

    def pairs(self, text, name):
        return [(s["artist"], s["title"]) for s in songs.parse_songs(text, name, log=quiet)]

    def test_markdown(self):
        text = ("# My mix\nSome words - about it, not a song.\n\n- Queen - Bohemian Rhapsody\n"
                "1. **Daft Punk** - [Get Lucky](https://example.com)\n- [ ] Massive Attack – Teardrop\n\n"
                "| # | Artist | Title |\n|---|:---|---:|\n| 1 | Blur | Song 2 |\n\n"
                "| a | b |\n|---|---|\n| x - y | z |\n\n```\nNot - this\n```\n> Nirvana - Lithium\n")
        self.assertEqual(self.pairs(text, "mix.md"), [
            ("Queen", "Bohemian Rhapsody"), ("Daft Punk", "Get Lucky"),
            ("Massive Attack", "Teardrop"), ("Blur", "Song 2"), ("Nirvana", "Lithium")])
        # Without list items, every line of a Markdown file counts
        self.assertEqual(self.pairs("# Mix\nQueen - Bohemian Rhapsody\n", "a.md"),
                         [("Queen", "Bohemian Rhapsody")])
        # In a .txt file, list markers are fine too
        self.assertEqual(self.pairs("1) Queen - Bohemian Rhapsody\n", "a.txt"),
                         [("Queen", "Bohemian Rhapsody")])

    def test_m3u_and_xspf(self):
        m3u = ('#EXTM3U\n#EXTINF:215,Queen - Bohemian Rhapsody\n/music/a.mp3\n'
               '#EXTINF:-1 tvg-name="x,y",Blur - Song 2\nhttp://host/y.mp3\n'
               '/music/03 - Nirvana - Lithium.flac\nC:\\Music\\Daft Punk - Get Lucky.mp3\n')
        self.assertEqual(self.pairs(m3u, "p.m3u8"), [
            ("Queen", "Bohemian Rhapsody"), ("Blur", "Song 2"), ("Nirvana", "Lithium"),
            ("Daft Punk", "Get Lucky")])
        xspf = ('<?xml version="1.0"?><playlist version="1" xmlns="http://xspf.org/ns/0/"><trackList>'
                '<track><title>Teardrop</title><creator>Massive Attack</creator></track>'
                '<track><location>file:///m/Blur%20-%20Song%202.mp3</location></track>'
                '</trackList></playlist>')
        self.assertEqual(self.pairs(xspf, "v.xspf"), [("Massive Attack", "Teardrop"), ("Blur", "Song 2")])
        with self.assertRaises(ValueError):
            songs.parse_songs('<!DOCTYPE x [<!ENTITY a "b">]><playlist/>', "v.xspf", log=quiet)

    def test_apple_music_export_and_encodings(self):
        d = Path(tempfile.mkdtemp())
        # The Music app exports UTF-16 tab-separated text with a .txt extension
        f = d / "Apple Music.txt"
        f.write_bytes("Name\tArtist\tAlbum\nTeardrop\tMassive Attack\tMezzanine\n".encode("utf-16"))
        got = songs.read_song_file(f, log=quiet)
        self.assertEqual((got.kind, [(s["artist"], s["title"]) for s in got.songs]),
                         ("table", [("Massive Attack", "Teardrop")]))
        self.assertFalse(got.editable)
        g = d / "old.txt"
        g.write_bytes("Beyoncé - Halo\n".encode("cp1252"))
        got = songs.read_song_file(g, log=quiet)
        self.assertEqual((got.songs[0]["artist"], got.encoding, got.editable), ("Beyoncé", "cp1252", False))
        h = d / "semi.csv"
        h.write_text("Song;Performer\nHalo;Beyoncé\n", encoding="utf-8")
        self.assertEqual(songs.load_songs(h, log=quiet)[0]["title"], "Halo")

    def test_finding_lists(self):
        d = Path(tempfile.mkdtemp())
        self.assertEqual(songs.pick_song_file(d), (None, []))
        (d / "README.md").write_text("x")
        (d / "requirements.txt").write_text("x")
        (d / "rock.md").write_text("a - b")
        self.assertEqual(songs.pick_song_file(d)[0].name, "rock.md")
        (d / "jazz.txt").write_text("a - b")
        self.assertEqual(songs.pick_song_file(d)[0], None)
        (d / "list.txt").write_text("a - b")
        self.assertEqual(songs.pick_song_file(d)[0].name, "list.txt")
        self.assertEqual(songs.project_dir(d / "rock.md").name, "rock.md.ytmusic")
        self.assertEqual(songs.unique_path(d / "rock.md").name, "rock (2).md")
        self.assertEqual(songs.pretty_name("summer_hits.txt"), "Summer hits")
        self.assertEqual(songs.pretty_name("My Mix.m3u8"), "My Mix")

    def test_lowercase_verdicts_and_labels(self):
        for v in C.VERDICT_ORDER:
            self.assertEqual(v, v.lower())
        self.assertEqual(C.label(C.NOT_FOUND), "Not found")

    @unittest.skipUnless(POSIX, "Unix permissions")
    def test_atomic_write_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "secret.txt"
            songs.atomic_write_text(p, "x", mode=0o600)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            # Without a mode: the umask read at start-up, never changed while running
            before = os.umask(0o022)
            os.umask(before)
            q = Path(d) / "plain.txt"
            songs.atomic_write_text(q, "x")
            self.assertEqual(stat.S_IMODE(q.stat().st_mode), 0o666 & ~songs._UMASK)
            self.assertEqual(os.umask(before), before)

    def test_csv_formulas_are_neutralised(self):
        self.assertEqual(songs.csv_safe("=HYPERLINK(1)"), "'=HYPERLINK(1)")
        self.assertEqual(songs.csv_safe("@SUM"), "'@SUM")
        self.assertEqual(songs.csv_safe("'Til I Collapse"), "'Til I Collapse")
        self.assertEqual(songs.csv_safe(250), "250")
        # A guarded cell reads back as the original title
        text = "Artist,Title\n'=Evil,'-ism\nEminem,'Til I Collapse\n"
        got = [(s["artist"], s["title"]) for s in songs.parse_songs(text, "x.csv", log=quiet)]
        self.assertEqual(got, [("=Evil", "-ism"), ("Eminem", "'Til I Collapse")])


class ProjectTests(unittest.TestCase):

    def test_throttled_save(self):
        with tempfile.TemporaryDirectory() as d:
            p = Project(Path(d))
            lst = songs.parse_songs("A - B\nC - D\n")
            p.sync(lst)
            self.assertTrue(p.save(force=False))          # first time: saves
            p.set_search_result(lst[0]["key"], [])
            self.assertFalse(p.save(force=False))         # too soon
            self.assertTrue(p.save())                     # forced
            self.assertFalse(p.save(force=False))         # nothing new
            data = json.loads((Path(d) / C.STATE_FILE).read_text())
            self.assertEqual(data["songs"][lst[0]["key"]]["verdict"], C.NOT_FOUND)

    def test_listener(self):
        with tempfile.TemporaryDirectory() as d:
            p = Project(Path(d))
            lst = songs.parse_songs("A - B\n")
            p.sync(lst)
            seen = []
            p.listeners.append(seen.append)
            p.reject(lst[0]["key"])
            self.assertEqual(seen, [lst[0]["key"]])

    def test_rejects_garbage_state(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / C.STATE_FILE).write_text("[1, 2]")
            with self.assertRaises(ValueError):
                Project(Path(d))


# ============================================================
# Credentials
# ============================================================

class CredentialTests(unittest.TestCase):

    def test_parse_minimizes(self):
        h = credentials.parse_headers(RAW_HEADERS)
        self.assertEqual(set(h), {"cookie", "x-goog-authuser", "user-agent"})
        self.assertEqual(h["cookie"], COOKIE)
        # a ytmusicapi browser.json is accepted too
        h2 = credentials.parse_headers(json.dumps({"Cookie": COOKIE, "X-Goog-AuthUser": "1",
                                                   "accept": "*/*"}))
        self.assertEqual(h2["x-goog-authuser"], "1")
        full = credentials.full_headers(h2)
        self.assertIn("SAPISIDHASH", full["authorization"])
        self.assertEqual(full["origin"], "https://music.youtube.com")

    def test_parse_rejects(self):
        for bad in ("", "accept: */*\nx-goog-authuser: 0\n", "cookie: SID=1\nx-goog-authuser: 0\n",
                    "{not json"):
            with self.assertRaises(credentials.CredentialError):
                credentials.parse_headers(bad)

    def test_keychain_roundtrip_chunked(self):
        kr = use_keychain()
        big = {"cookie": COOKIE + "; " + "; ".join(f"C{i}={os.urandom(40).hex()}" for i in range(80))}
        self.assertEqual(credentials.save(big), "keychain")
        self.assertEqual(credentials.stored_in(), "keychain")
        self.assertGreater(len(kr.data), 2)                      # split into chunks
        self.assertTrue(all(len(v) <= credentials.CHUNK + 50 for v in kr.data.values()))
        self.assertNotIn("secret-sid", "".join(kr.data.values()))  # not stored as plain text
        self.assertEqual(credentials.load()["cookie"], big["cookie"])
        self.assertFalse(credentials.enc_path().exists())
        self.assertEqual(credentials.delete(), ["keychain"])
        self.assertEqual(kr.data, {})
        with self.assertRaises(credentials.CredentialError):
            credentials.load()

    def test_encrypted_file(self):
        use_no_keychain()
        self.assertFalse(credentials.keychain_available())
        with self.assertRaises(credentials.CredentialError):
            credentials.save({"cookie": COOKIE}, passphrase="short")
        self.assertEqual(credentials.save({"cookie": COOKIE}, passphrase="correct horse battery"), "file")
        path = credentials.enc_path()
        if POSIX:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertNotIn(b"secret-sid", path.read_bytes())
        self.assertEqual(credentials.stored_in(), "file")
        with self.assertRaises(credentials.Locked):
            credentials.load()
        with self.assertRaises(credentials.Locked):
            credentials.load("wrong passphrase!!")
        self.assertEqual(credentials.load("correct horse battery")["cookie"], COOKIE)
        # tampering is detected
        doc = json.loads(path.read_text())
        doc["data"] = doc["data"][:-6] + ("A" if doc["data"][-6] != "A" else "B") + doc["data"][-5:]
        path.write_text(json.dumps(doc))
        with self.assertRaises(credentials.Locked):
            credentials.load("correct horse battery")
        # absurd key derivation settings are refused instead of hanging
        doc["n"] = 2 ** 40
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(credentials.CredentialError, "damaged"):
            credentials.load("correct horse battery")
        self.assertEqual(credentials.delete(), ["file"])
        self.assertFalse(path.exists())

    def test_saving_to_keychain_removes_file(self):
        use_no_keychain()
        credentials.save({"cookie": COOKIE}, passphrase="correct horse battery")
        use_keychain_keep = MemoryKeyring()
        keyring.set_keyring(use_keychain_keep)
        credentials.save({"cookie": COOKIE})
        self.assertFalse(credentials.enc_path().exists())
        credentials.delete()

    def test_redaction(self):
        text = short('401 {"cookie": "SID=abc; __Secure-3PAPISID=xyz"} SAPISID=qq; HSID=zz', 500)
        for secret in ("abc", "xyz", "qq", "zz"):
            self.assertNotIn(secret, text)


# ============================================================
# Importer
# ============================================================

@mock.patch.object(importer_mod, "YTMusic", FakeYT)
@mock.patch.object(C, "RETRY_DELAYS", [0.01, 0.01])
class ImporterTests(unittest.TestCase):

    def setUp(self):
        reset_fake()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, **kw):
        project = Project(self.dir)
        imp = Importer(project, AUTH, log=quiet, interval=0, **kw)
        imp.connect()
        return project, imp

    def test_connect_reads_account(self):
        _, imp = self.make()
        self.assertEqual(imp.account, {"name": "Test User", "handle": "@test"})
        self.assertNotIn("SAPISIDHASH 123_abc", json.dumps(FakeYT.last_auth))

    def test_bad_auth(self):
        with self.assertRaises(AuthError):
            Importer(Project(self.dir), None, log=quiet).connect()
        with self.assertRaises(AuthError):
            Importer(Project(self.dir), {"cookie": "SID=1"}, log=quiet).connect()
        FakeYT.auth_fail = True
        with self.assertRaises(AuthError):
            Importer(Project(self.dir), AUTH, log=quiet).connect()

    def test_parallel_search_and_add(self):
        lst = songs.parse_songs("\n".join(f"artist{i} - title{i}" for i in range(40))
                                + "\nnothing - here\n")
        project, imp = self.make(workers=4)
        counts = imp.search(lst)
        self.assertEqual(counts[C.SAFE], 40)
        self.assertEqual(counts[C.NOT_FOUND], 1)
        data = json.loads((self.dir / C.STATE_FILE).read_text())
        self.assertEqual(sum(1 for r in data["songs"].values() if r["verdict"] == C.SAFE), 40)
        self.assertTrue((self.dir / C.RESULTS_FILE).exists())

        imp.ensure_playlist(name="Test")
        self.assertEqual(imp.add(songs=lst)["added"], 40)
        self.assertEqual(len(FakeYT.added), 40)
        self.assertEqual(imp.add(songs=lst)["added"], 0)     # nothing left to do

    def test_retry_then_error(self):
        lst = songs.parse_songs("flaky - one\nbroken - two\n")
        FakeYT.fail_queries = {"flaky one": 1, "broken two": 99}
        _, imp = self.make(workers=2)
        counts = imp.search(lst)
        self.assertEqual(counts[C.SAFE], 1)
        self.assertEqual(counts[C.ERROR], 1)
        FakeYT.fail_queries = {}
        self.assertEqual(imp.search(lst)[C.SAFE], 1)          # ERROR songs are retried

    def test_auth_error_stops_everything(self):
        lst = songs.parse_songs("\n".join(f"a{i} - t{i}" for i in range(20)))
        _, imp = self.make(workers=3)
        FakeYT.auth_fail = True
        with self.assertRaises(AuthError):
            imp.search(lst)
        self.assertLessEqual(FakeYT.calls, 6)

    def test_stop(self):
        lst = songs.parse_songs("\n".join(f"a{i} - t{i}" for i in range(200)))
        FakeYT.delay = 0.02
        project, imp = self.make(workers=3)
        threading.Timer(0.15, imp.stop_event.set).start()
        t0 = time.monotonic()
        with self.assertRaises(StopRequested):
            imp.search(lst)
        self.assertLess(time.monotonic() - t0, 2)
        done = sum(1 for r in project.songs.values() if r["verdict"] != C.PENDING)
        self.assertTrue(0 < done < 200)
        data = json.loads((self.dir / C.STATE_FILE).read_text())
        self.assertEqual(sum(1 for r in data["songs"].values() if r["verdict"] != C.PENDING), done)

    def test_parallel_is_faster(self):
        lst = songs.parse_songs("\n".join(f"a{i} - t{i}" for i in range(24)))
        FakeYT.delay = 0.05
        _, imp = self.make(workers=1)
        t0 = time.monotonic()
        imp.search(lst)
        serial = time.monotonic() - t0
        (self.dir / C.STATE_FILE).unlink()
        _, imp = self.make(workers=4)
        t0 = time.monotonic()
        imp.search(lst)
        self.assertLess(time.monotonic() - t0, serial / 2.5)

    def test_rate_limiter_spacing(self):
        lim = importer_mod.RateLimiter(0.05, time.sleep)
        t0 = time.monotonic()
        threads = [threading.Thread(target=lim.acquire) for _ in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertGreaterEqual(time.monotonic() - t0, 0.05 * 5 - 0.01)


# ============================================================
# Command line
# ============================================================

@mock.patch.object(importer_mod, "YTMusic", FakeYT)
class CliTests(unittest.TestCase):

    def setUp(self):
        reset_fake()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        credentials.delete()

    def run_cli(self, *argv):
        with mock.patch("sys.stdout") as out, mock.patch("sys.stdin") as stdin:
            stdin.isatty.return_value = False
            code = cli.main(list(argv))
        printed = "".join(c.args[0] for c in out.write.call_args_list if c.args)
        return code, printed

    def test_login_from_file_and_delete(self):
        use_keychain()
        src = self.dir / "browser.json"
        src.write_text(json.dumps({"cookie": COOKIE, "x-goog-authuser": "0"}))
        code, out = self.run_cli("login", "--from-file", str(src), "--delete-file")
        self.assertEqual(code, 0, out)
        self.assertFalse(src.exists())
        self.assertEqual(credentials.stored_in(), "keychain")
        self.assertNotIn("secret-sid", out)

        code, out = self.run_cli("account")
        self.assertEqual(code, 0, out)
        self.assertIn("Test User", out)

        (self.dir / "list.txt").write_text("queen - bohemian\nnothing - x\n")
        code, out = self.run_cli("all", str(self.dir / "list.txt"), "--name", "P", "-w", "2")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(FakeYT.added), 1)

        code, out = self.run_cli("logout")
        self.assertEqual(code, 0)
        self.assertEqual(credentials.stored_in(), "")
        code, out = self.run_cli("search", str(self.dir))
        self.assertEqual(code, 1)
        self.assertIn("Not signed in", out)
        self.assertTrue((self.dir / "list.txt.ytmusic" / "state.json").exists())

    def test_login_rejected_is_not_stored(self):
        use_keychain()
        FakeYT.auth_fail = True
        src = self.dir / "h.txt"
        src.write_text(RAW_HEADERS)
        code, out = self.run_cli("login", "--from-file", str(src))
        self.assertEqual(code, 1)
        self.assertEqual(credentials.stored_in(), "")

    def test_unrecognised_sign_in_is_not_stored(self):
        use_keychain()
        FakeYT.anonymous = True
        src = self.dir / "h.txt"
        src.write_text(RAW_HEADERS)
        code, out = self.run_cli("login", "--from-file", str(src))
        self.assertEqual(code, 1)
        self.assertIn("did not recognise", out)
        self.assertEqual(credentials.stored_in(), "")

    def test_missing_packages_message(self):
        with mock.patch.object(cli, "missing_packages", return_value=["keyring", "cryptography"]):
            code, out = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("pip install -r requirements.txt", out)

    def test_encrypted_file_needs_terminal(self):
        use_no_keychain()
        credentials.save({"cookie": COOKIE}, passphrase="correct horse battery")
        (self.dir / "list.txt").write_text("a - b\n")
        code, out = self.run_cli("search", str(self.dir / "list.txt"))
        self.assertEqual(code, 1)
        self.assertIn("passphrase", out)

    def test_list_argument(self):
        (self.dir / "a.md").write_text("- a - b\n")
        (self.dir / "b.txt").write_text("c - d\n")
        code, out = self.run_cli("status", str(self.dir))
        self.assertEqual(code, 1)
        self.assertIn("Several song lists", out)
        code, out = self.run_cli("status", str(self.dir / "a.md"))
        self.assertEqual(code, 0, out)
        self.assertIn("a.md: 1 songs", out)
        with mock.patch("ytmi.server.serve", return_value=0) as serve:
            self.assertEqual(self.run_cli(str(self.dir / "b.txt"))[0], 0)
        self.assertEqual(serve.call_args.kwargs["list_arg"], self.dir / "b.txt")

    def test_login_with_browser(self):
        use_keychain()
        credentials.save({"cookie": COOKIE})          # replaced by the browser choice
        with mock.patch("ytmi.browsers.read_cookie_header", return_value=COOKIE):
            code, out = self.run_cli("login", "--browser", "firefox")
            self.assertEqual(code, 0, out)
            self.assertIn("Nothing was stored", out)
            self.assertEqual(credentials.stored_in(), "browser")
            self.assertFalse(any(v for v in keyring.get_keyring().data.values()))
            self.assertNotIn("secret", credentials.browser_path().read_text())
            if POSIX:
                self.assertEqual(stat.S_IMODE(credentials.browser_path().stat().st_mode), 0o600)
            self.assertEqual(credentials.load()["cookie"], COOKIE)
            code, out = self.run_cli("account")
            self.assertIn("Firefox", out)
        code, out = self.run_cli("logout")
        self.assertEqual(credentials.stored_in(), "")


def spotify_zip(extra=None) -> bytes:
    """A made-up Spotify "Account data" export."""
    import io
    import zipfile
    p1 = {"playlists": [
        {"name": "Road trip", "lastModifiedDate": "2024-05-01", "items": [
            {"track": {"trackName": "Bohemian Rhapsody - Remastered 2011", "artistName": "Queen",
                       "albumName": "A Night at the Opera", "trackUri": "spotify:track:1"},
             "episode": None, "localTrack": None, "addedDate": "2024-05-01"},
            {"track": None, "episode": {"episodeName": "A podcast", "showName": "Show"}, "localTrack": None},
            {"track": None, "episode": None, "localTrack": {"uri": "spotify:local:Massive+Attack:Mezzanine:Teardrop:330"}},
        ]},
        {"name": "AC/DC: best?", "items": [{"track": {"trackName": "Thunderstruck", "artistName": "AC/DC"}}]},
        {"name": "Empty", "items": []},
    ]}
    p2 = {"playlists": [{"name": "Gym", "items": [{"track": {"trackName": "Song 2", "artistName": "Blur"}}]}]}
    lib = {"tracks": [{"artist": "Daft Punk", "album": "RAM", "track": "Get Lucky", "uri": "spotify:track:2"}],
           "albums": [], "shows": []}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Spotify Account Data/Playlist1.json", json.dumps(p1))
        z.writestr("Spotify Account Data/Playlist2.json", json.dumps(p2))
        z.writestr("Spotify Account Data/YourLibrary.json", json.dumps(lib))
        z.writestr("Spotify Account Data/Userdata.json", json.dumps({"email": "x"}))
        z.writestr("../Playlist9.json", json.dumps({"playlists": []}))
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


class ConvertTests(unittest.TestCase):

    def test_read_zip(self):
        from ytmi import convert
        lists = convert.read_export_bytes(spotify_zip(), "my_spotify_data.zip")
        self.assertEqual([p.name for p in lists], ["Liked songs", "Road trip", "AC/DC: best?", "Empty", "Gym"])
        road = lists[1]
        self.assertEqual(road.tracks, [("Queen", "Bohemian Rhapsody - Remastered 2011", "A Night at the Opera"),
                                       ("Massive Attack", "Teardrop", "Mezzanine")])
        self.assertEqual(road.skipped, 1)            # the podcast episode
        self.assertEqual(lists[0].tracks, [("Daft Punk", "Get Lucky", "RAM")])

    def test_write_and_read_back(self):
        from ytmi import convert
        d = Path(tempfile.mkdtemp())
        lists = convert.read_export_bytes(spotify_zip(), "x.zip")
        written = convert.write_lists(lists, d)
        self.assertEqual(sorted(p.name for p in written),
                         ["AC DC best.csv", "Gym.csv", "Liked songs.csv", "Road trip.csv"])
        got = songs.load_songs(d / "Road trip.csv", log=quiet)
        self.assertEqual([(s["artist"], s["title"]) for s in got],
                         [("Queen", "Bohemian Rhapsody - Remastered 2011"), ("Massive Attack", "Teardrop")])
        # Titles that look like spreadsheet formulas are neutralised, and read back unchanged
        evil = convert.Playlist("Evil", [("=cmd|' /C calc'!A0", "Song", "")])
        path = convert.write_lists([evil], d)[0]
        self.assertIn("'=cmd", path.read_text(encoding="utf-8"))
        self.assertEqual(songs.load_songs(path, log=quiet)[0]["artist"], "=cmd|' /C calc'!A0")
        path.unlink()
        # Converting again reuses identical files instead of making copies
        again = convert.write_lists(lists, d)
        self.assertEqual(sorted(again), sorted(written))
        self.assertEqual(len(list(d.iterdir())), 4)
        self.assertFalse((d.parent / "Playlist9.json").exists())

    def test_wrong_files(self):
        from ytmi import convert
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("Spotify Extended Streaming History/Streaming_History_Audio_2024.json", "[]")
        with self.assertRaisesRegex(convert.ExportError, "Account data"):
            convert.read_export_bytes(buf.getvalue(), "my_spotify_data.zip")
        with self.assertRaises(convert.ExportError):
            convert.read_export_bytes(b"PK\x03\x04 broken", "x.zip")
        with self.assertRaises(convert.ExportError):
            convert.read_export_bytes(b"{}", "Playlist1.json")
        with self.assertRaises(convert.ExportError):
            convert.read_export_bytes(b"hello", "notes.txt")
        self.assertEqual(convert.safe_file_name("CON"), "Playlist CON")
        self.assertEqual(convert.safe_file_name("..."), "Playlist")

    def test_folder_and_cli(self):
        import zipfile
        d = Path(tempfile.mkdtemp())
        (d / "export.zip").write_bytes(spotify_zip())
        with zipfile.ZipFile(d / "export.zip") as z:
            (d / "unpacked").mkdir()
            (d / "unpacked" / "Playlist2.json").write_bytes(z.read("Spotify Account Data/Playlist2.json"))
        from ytmi import convert
        self.assertEqual([p.name for p in convert.read_export(d / "unpacked")], ["Gym"])
        run = CliTests.run_cli
        code, out = run(self, "convert", str(d / "export.zip"), "--list")
        self.assertEqual(code, 0, out)
        self.assertIn("Road trip (2 songs, 1 podcasts or unreadable entries left out)", out)
        self.assertFalse(list(d.glob("*.csv")))
        code, out = run(self, "convert", str(d / "export.zip"), "--only", "gym", "-o", str(d / "lists"))
        self.assertEqual((code, [p.name for p in (d / "lists").iterdir()]), (0, ["Gym.csv"]), out)
        code, out = run(self, "convert", str(d / "export.zip"), "--only", "nope")
        self.assertEqual(code, 1)


class BrowserCookieTests(unittest.TestCase):
    """Reads a made-up Firefox profile: never your real browser."""

    def make_profile(self, rows):
        import sqlite3
        d = Path(tempfile.mkdtemp())
        db = sqlite3.connect(d / "cookies.sqlite")
        db.execute("CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, originAttributes TEXT, name TEXT, "
                   "value TEXT, host TEXT, path TEXT, expiry INTEGER, isSecure INTEGER, isHttpOnly INTEGER)")
        far = int(time.time()) + 86400
        db.executemany("INSERT INTO moz_cookies (originAttributes, name, value, host, path, expiry, "
                       "isSecure, isHttpOnly) VALUES ('', ?, ?, ?, '/', ?, 1, 0)",
                       [(n, v, h, far) for n, v, h in rows])
        db.commit()
        db.close()
        return d

    def test_reads_only_youtube_cookies(self):
        from ytmi import browsers
        d = self.make_profile([("__Secure-3PAPISID", "abc", ".youtube.com"),
                               ("SID", "sid", ".youtube.com"),
                               ("bank", "nope", ".bank.example")])
        header = browsers.read_cookie_header("firefox", str(d))
        self.assertIn("__Secure-3PAPISID=abc", header)
        self.assertIn("SID=sid", header)
        self.assertNotIn("bank", header)
        h = browsers.headers_from_browser("firefox", str(d), "2")
        self.assertEqual(h["x-goog-authuser"], "2")

    def test_signed_out_browser(self):
        from ytmi import browsers
        d = self.make_profile([("PREF", "x", ".youtube.com")])
        with self.assertRaisesRegex(credentials.CredentialError, "signed in to YouTube"):
            browsers.read_cookie_header("firefox", str(d))


@mock.patch.object(importer_mod, "YTMusic", FakeYT)
class RefreshTests(unittest.TestCase):

    def test_run_refreshing(self):
        imp = Importer(None, {"cookie": COOKIE}, log=lambda *a, **k: None)
        runs = []

        def steps():
            runs.append(imp._auth["cookie"])
            if len(runs) == 1:
                raise AuthError("expired")
        imp.run_refreshing(steps, lambda: {"cookie": COOKIE + "; NEW=1"})
        self.assertEqual(runs, [COOKIE, COOKIE + "; NEW=1"])
        # Same cookies again: nothing to retry with
        with self.assertRaises(AuthError):
            imp.run_refreshing(lambda: (_ for _ in ()).throw(AuthError("x")),
                               lambda: {"cookie": COOKIE + "; NEW=1"})
        with self.assertRaises(AuthError):
            imp.run_refreshing(lambda: (_ for _ in ()).throw(AuthError("x")), None)

    def test_find_accounts_stops_at_repeat(self):
        accounts = importer_mod.find_accounts({"cookie": COOKIE})
        self.assertEqual([a["authuser"] for a in accounts], ["0"])
        self.assertEqual(accounts[0]["name"], "Test User")


# ============================================================
# Web server
# ============================================================

@mock.patch.object(importer_mod, "YTMusic", FakeYT)
class ServerTests(unittest.TestCase):

    def setUp(self):
        reset_fake()
        use_keychain()
        from ytmi import server
        self.server = server
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / "list.txt").write_text("queen - bohemian\ndaft - lucky\nnothing - x\n")
        hub = server.Hub()
        self.session = server.Session(hub, list_path=d / "list.txt", auto_sign_in=False)
        self.httpd, self.access = server.make_server(self.session, hub, 0)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.cookie = f"{server.COOKIE}={self.access.session_secret}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()
        credentials.delete()

    def req(self, method, path, body=None, cookie=True, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"X-Requested-With": "ytmi"}
        if cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body)
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        raw = r.read()
        hdrs = dict(r.getheaders())
        conn.close()
        try:
            return r.status, json.loads(raw), hdrs
        except ValueError:
            return r.status, raw, hdrs

    def test_refused_requests_are_not_read(self):
        import socket
        # Claims a 30 MB body but sends none: if the server tried to read it, it would hang
        for extra in ("", f"Cookie: {self.cookie}\r\nOrigin: https://evil.example\r\n"):
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
                sock.sendall((f"POST /api/list HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n{extra}"
                              "Content-Type: text/plain\r\nContent-Length: 30000000\r\n\r\n").encode())
                status = sock.recv(64).split(b" ")[1]
            self.assertIn(status, (b"401", b"403"))

    def test_access_control(self):
        self.assertEqual(self.req("GET", "/api/state", cookie=False)[0], 401)
        self.assertEqual(self.req("GET", "/", cookie=False)[0], 401)
        self.assertEqual(self.req("POST", "/api/stop", {}, headers={"X-Requested-With": ""})[0], 403)
        self.assertEqual(self.req("POST", "/api/stop", {}, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/api/state", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.req("GET", "/api/state", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/../credentials.py")[0], 404)

        # the launch link works exactly once
        link = self.access.new_link()
        token = link.split("?t=")[1]
        status, _, hdrs = self.req("GET", f"/?t={token}", cookie=False)
        self.assertEqual(status, 303)
        self.assertIn("HttpOnly", hdrs["Set-Cookie"])
        self.assertIn("SameSite=Strict", hdrs["Set-Cookie"])
        self.assertNotIn(token, hdrs["Set-Cookie"])
        self.assertEqual(self.req("GET", f"/?t={token}", cookie=False)[0], 403)

        status, _, hdrs = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", hdrs["Content-Security-Policy"])
        self.assertNotIn("'unsafe-inline'", hdrs["Content-Security-Policy"].split("script-src")[1].split(";")[0])

    def test_sign_in_flow_and_full_job(self):
        status, st, _ = self.req("GET", "/api/state")
        self.assertEqual(len(st["rows"]), 3)
        self.assertFalse(st["account"]["signed_in"])
        self.assertEqual(self.req("POST", "/api/job", {"kind": "search"})[1]["error"], "not_signed_in")

        self.assertEqual(self.req("POST", "/api/login", {"headers": "garbage"})[0], 400)
        FakeYT.anonymous = True
        status, res, _ = self.req("POST", "/api/login", {"headers": RAW_HEADERS})
        self.assertEqual(status, 400)
        self.assertIn("did not recognise", res["message"])
        self.assertEqual(credentials.stored_in(), "")
        FakeYT.anonymous = False
        status, st, _ = self.req("POST", "/api/login", {"headers": RAW_HEADERS})
        self.assertEqual(status, 200, st)
        self.assertTrue(st["account"]["signed_in"])
        self.assertEqual(st["account"]["name"], "Test User")
        self.assertEqual(st["account"]["stored"], "keychain")
        self.assertNotIn("secret-sid", json.dumps(st))           # never sent to the page

        self.assertEqual(self.req("POST", "/api/job", {"kind": "all"})[1]["error"], "need_name")
        status, _, _ = self.req("POST", "/api/job", {"kind": "all", "playlist": {"name": "P"}, "workers": 2})
        self.assertEqual(status, 200)
        for _ in range(100):
            st = self.req("GET", "/api/state")[1]
            if not st["job"]["running"]:
                break
            time.sleep(0.05)
        self.assertEqual(st["job"]["result"], "ok", st["job"])
        self.assertEqual(sorted(r["verdict"] for r in st["rows"]), ["not_found", "safe", "safe"])
        self.assertEqual(sum(r["added"] for r in st["rows"]), 2)
        self.assertNotIn("secret-sid", json.dumps(st["logs"]))

        key = next(r["key"] for r in st["rows"] if r["verdict"] == "not_found")
        qkey = key.replace(" ", "%20")
        status, res, _ = self.req("POST", "/api/lookup", {"key": key, "link": "https://youtu.be/dQw4w9WgXcQ"})
        self.assertEqual(status, 200, res)
        self.assertEqual(res["candidate"]["duration"], "2:05")
        self.assertEqual(self.req("GET", "/api/song?key=" + qkey)[1]["verdict"], "manual")
        status, res, _ = self.req("POST", "/api/search", {"key": key, "query": "foo bar"})
        self.assertTrue(res["results"])
        self.req("POST", "/api/action", {"action": "reject", "keys": [key]})
        self.assertEqual(self.req("GET", "/api/song?key=" + qkey)[1]["verdict"], "skipped")
        # a bogus candidate is refused
        self.assertEqual(self.req("POST", "/api/action", {"action": "choose", "keys": [key],
                                                          "candidate": {"video_id": "<script>"}})[0], 400)

        res = self.req("POST", "/api/export", {})[1]
        self.assertEqual(Path(res["path"]).read_text().count("watch?v="), 2)

        status, acct, _ = self.req("POST", "/api/logout", {})
        self.assertFalse(acct["signed_in"])
        self.assertEqual(credentials.stored_in(), "")

    def test_encrypted_file_unlock(self):
        use_no_keychain()
        self.session._stored = None
        st = self.req("GET", "/api/state")[1]
        self.assertFalse(st["account"]["keychain"])
        self.assertEqual(self.req("POST", "/api/login", {"headers": RAW_HEADERS})[1]["error"],
                         "need_passphrase")
        status, st, _ = self.req("POST", "/api/login", {"headers": RAW_HEADERS,
                                                        "passphrase": "correct horse battery"})
        self.assertEqual(status, 200, st)
        self.assertEqual(st["account"]["stored"], "file")

        self.session._set_auth(None)                     # as after a restart
        self.assertEqual(self.req("POST", "/api/job", {"kind": "search"})[1]["error"], "locked")
        self.assertEqual(self.req("POST", "/api/unlock", {"passphrase": "nope nope nope"})[1]["error"],
                         "wrong_passphrase")
        status, acct, _ = self.req("POST", "/api/unlock", {"passphrase": "correct horse battery"})
        self.assertEqual(status, 200)
        self.assertTrue(acct["signed_in"])

    def test_list_edit(self):
        import base64
        b64 = lambda t, enc="utf-8": base64.b64encode(t.encode(enc)).decode()
        status, st, _ = self.req("POST", "/api/list", {"text": "a - b\nc - d"})
        self.assertEqual(len(st["rows"]), 2)
        status, st, _ = self.req("POST", "/api/upload", {"name": "x.csv", "data": b64("title,artist\nT,A\n")})
        self.assertEqual(len(st["rows"]), 1)
        self.assertEqual((st["list"]["name"], st["list"]["editable"]), ("x.csv", False))
        self.assertEqual(self.req("POST", "/api/list", {"text": "a - b"})[0], 400)
        # Uploading a different file with the same name never overwrites it
        status, st, _ = self.req("POST", "/api/upload", {"name": "x.csv", "data": b64("title,artist\nU,B\n")})
        self.assertEqual(st["list"]["name"], "x (2).csv")
        status, st, _ = self.req("POST", "/api/upload",
                                 {"name": "Apple.txt", "data": b64("Name\tArtist\nT\tA\n", "utf-16")})
        self.assertEqual((status, len(st["rows"])), (200, 1))
        self.assertEqual(self.req("POST", "/api/upload", {"name": "x.exe", "data": ""})[0], 400)
        self.assertEqual(self.req("POST", "/api/upload", {"name": "y.txt", "data": "%%%"})[0], 400)
        self.assertEqual(self.req("POST", "/api/upload", {"name": "../../evil.txt", "data": b64("a - b")})[0], 200)
        self.assertFalse((Path(self.tmp.name).parent.parent / "evil.txt").exists())
        # Lists in the folder, choosing one, and a new empty list
        names = [Path(p).name for p in self.req("GET", "/api/lists")[1]["files"]]
        self.assertIn("list.txt", names)
        self.assertNotIn("list.txt.ytmusic", names)
        status, st, _ = self.req("POST", "/api/config", {"input": str(Path(self.tmp.name) / "list.txt")})
        self.assertEqual((status, st["list"]["default_name"]), (200, "List"))
        status, st, _ = self.req("POST", "/api/list", {"text": "e - f", "new": True})
        self.assertEqual(st["list"]["name"], "songs.txt")

    def test_spotify_export(self):
        import base64
        data = base64.b64encode(spotify_zip()).decode()
        status, r, _ = self.req("POST", "/api/convert/save", {"indexes": [0]})
        self.assertEqual(status, 400)
        status, r, _ = self.req("POST", "/api/convert/preview", {"name": "my_spotify_data.zip", "data": data})
        self.assertEqual(status, 200, r)
        self.assertEqual(r["playlists"][1], {"name": "Road trip", "songs": 2, "skipped": 1})
        status, r, _ = self.req("POST", "/api/convert/save", {"indexes": [1, 4]})
        self.assertEqual(status, 200, r)
        self.assertEqual([Path(p).name for p in r["written"]], ["Road trip.csv", "Gym.csv"])
        self.assertEqual((r["list"]["name"], len(r["rows"])), ("Road trip.csv", 2))
        self.assertTrue((Path(self.tmp.name) / "Gym.csv").exists())
        bad = base64.b64encode(b"not a zip").decode()
        status, r, _ = self.req("POST", "/api/convert/preview", {"name": "x.zip", "data": bad})
        self.assertEqual((status, r["error"]), (400, "bad_export"))

    def test_browser_sign_in_and_accounts(self):
        status, st, _ = self.req("POST", "/api/login/browser", {"browser": "nope"})
        self.assertEqual(status, 400)
        two = [{"authuser": "0", "name": "A", "handle": "@a"}, {"authuser": "1", "name": "B", "handle": "@b"}]
        with mock.patch("ytmi.browsers.read_cookie_header", return_value=COOKIE), \
                mock.patch.object(self.server, "find_accounts", return_value=two):
            status, r, _ = self.req("POST", "/api/login/browser", {"browser": "firefox"})
            self.assertEqual((status, [a["name"] for a in r["choose"]]), (200, ["A", "B"]))
            self.assertEqual(credentials.stored_in(), "")
            status, st, _ = self.req("POST", "/api/login/browser", {"browser": "firefox", "authuser": "1"})
            self.assertEqual(status, 200, st)
        self.assertEqual(st["account"]["stored"], "browser")
        self.assertEqual(credentials.browser_choice()["authuser"], "1")
        self.assertNotIn("secret", json.dumps(st))
        with mock.patch("ytmi.browsers.read_cookie_header",
                        side_effect=credentials.CredentialError("not signed in")):
            status, r, _ = self.req("POST", "/api/login/browser", {"browser": "chrome"})
        self.assertEqual((status, r["error"]), (400, "browser"))
        self.assertEqual(credentials.browser_choice()["browser"], "firefox")

    def test_passphrase_is_reused(self):
        use_no_keychain()
        credentials.save({"cookie": COOKIE}, passphrase="correct horse battery")
        self.session._stored = None
        self.req("POST", "/api/unlock", {"passphrase": "correct horse battery"})
        status, st, _ = self.req("GET", "/api/state")
        self.assertTrue(st["account"]["passphrase_known"])
        # Signing in again needs no passphrase: the one already used is kept
        status, st, _ = self.req("POST", "/api/login", {"headers": RAW_HEADERS})
        self.assertEqual(status, 200, st)
        self.assertEqual(credentials.load("correct horse battery")["cookie"], COOKIE)

    def test_expired_browser_sign_in_resumes(self):
        with mock.patch("ytmi.browsers.read_cookie_header", return_value=COOKIE):
            self.req("POST", "/api/login/browser", {"browser": "firefox", "authuser": "0"})
        fresh = COOKIE + "; NEW=1"
        calls = {"n": 0}
        real_search = FakeYT.search

        def search(yt, *a, **k):
            # The first sign-in expires during the search
            if "NEW" not in FakeYT.last_auth["cookie"]:
                calls["n"] += 1
                raise Exception("HTTP 401: Unauthorized")
            return real_search(yt, *a, **k)
        with mock.patch.object(FakeYT, "search", search), \
                mock.patch("ytmi.browsers.read_cookie_header", return_value=fresh):
            self.assertEqual(self.req("POST", "/api/job", {"kind": "search"})[0], 200)
            for _ in range(100):
                if not self.session.job_info.get("running"):
                    break
                time.sleep(0.05)
        self.assertEqual(self.session.job_info["result"], "ok", self.session.job_info)
        self.assertGreater(calls["n"], 0)
        self.assertEqual(self.session.project.counts()["total"], 3)


if __name__ == "__main__":
    unittest.main()

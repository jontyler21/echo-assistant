"""Tests for spotify_host.py with the Spotify Web API and the local control port mocked.
Run: python3 -m unittest test_spotify_host -v   (no network, no credentials)"""
import http.client
import json
import os
import stat
import tempfile
import time
import unittest
from unittest import mock

import spotify_host as sh

DEV = {"devices": [{"id": "phone1", "name": "Pixel"}, {"id": "dev42", "name": "Echo Show (host)"}]}


def tr(name, artists, uri):
    return {"name": name, "uri": uri, "artists": [{"name": a} for a in artists]}


class FakeHTTP:
    """Records calls; answers by (method, path-prefix)."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method, url, data=None, headers=None, timeout=6.0):
        self.calls.append((method, url, data, headers))
        for (m, prefix), resp in self.routes.items():
            if m == method and prefix in url:
                return resp(url, data) if callable(resp) else resp
        return 404, None

    def find(self, method, part):
        return [c for c in self.calls if c[0] == method and part in c[1]]


class NoNetwork(unittest.TestCase):
    """Spotify that cannot be reached is a SpotifyError with words to say, as the callers (voice, phone remote) expect."""

    def setUp(self):
        sh._dev_cache.clear()
        self.addCleanup(sh._dev_cache.clear)
        self.calls = []

        def http(method, url, data=None, headers=None, timeout=6.0):
            self.calls.append(url)
            raise self.error
        for p in (mock.patch.object(sh, "_http", http), mock.patch.object(sh, "_local", lambda *a, **k: {}),
                  mock.patch.object(sh, "client_id", lambda: "abc123"),
                  mock.patch.object(sh, "_load_token", lambda: {"access_token": "a1", "expires_at": self.expires, "refresh_token": "r"})):
            p.start()
            self.addCleanup(p.stop)

    def test_every_call(self):
        for self.error in (TimeoutError("timed out"), ConnectionResetError(), http.client.RemoteDisconnected()):
            for self.expires in (time.time() + 3000, 0):              # the call itself, the sign-in refresh
                for call in (sh.pause, sh.next_track, sh.now_playing):
                    with self.assertRaisesRegex(sh.SpotifyError, "did not answer"):
                        call()

    def test_a_command_that_may_have_arrived_is_not_sent_again(self):
        self.error, self.expires = TimeoutError("timed out"), time.time() + 3000
        sh._dev_cache[sh.DEVICE_NAME] = ("dev42", time.time())
        with self.assertRaises(sh.SpotifyError):
            sh._player("POST", "/me/player/next")
        self.assertEqual(len(self.calls), 1)


class Base(unittest.TestCase):
    def setUp(self):
        sh._dev_cache.clear()      # the device id cache must not carry over between tests
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.p = [mock.patch.object(sh, "CONF_DIR", d),
                  mock.patch.object(sh, "APP_ENV", os.path.join(d, "app.env")),
                  mock.patch.object(sh, "TOKEN_FILE", os.path.join(d, "token.json"))]
        for x in self.p:
            x.start()
        with open(sh.APP_ENV, "w") as f:
            f.write("SPOTIFY_CLIENT_ID=abc123\n")
        sh._save_token({"refresh_token": "r1", "access_token": "a1", "expires_at": time.time() + 3000})

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def http(self, extra=None):
        routes = {("GET", "/me/player/devices"): (200, DEV),
                  ("PUT", "/me/player/play"): (204, None),
                  ("PUT", "/me/player/pause"): (204, None),
                  ("POST", "/me/player/next"): (204, None),
                  ("POST", "/me/player/previous"): (204, None)}
        routes.update(extra or {})
        f = FakeHTTP(routes)
        patcher = mock.patch.object(sh, "_http", f)
        patcher.start()
        self.addCleanup(patcher.stop)
        return f


class TestQuery(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(sh.parse_query("some jazz"), ("jazz", None))
        self.assertEqual(sh.parse_query("the album Abbey Road"), ("abbey road", "album"))
        self.assertEqual(sh.parse_query("my chill playlist"), ("chill", "playlist"))
        self.assertEqual(sh.parse_query("Hey Jude by the Beatles"), ("hey jude by the beatles", None))
        self.assertEqual(sh.parse_query("Daft Punk on Spotify"), ("daft punk", None))
        self.assertEqual(sh.parse_query("some jazz music"), ("jazz", None))
        self.assertEqual(sh.parse_query("Marla Quill's podcast on Spotify"), ("marla quill", "show"))
        self.assertEqual(sh.parse_query("the Ned Harlow podcast"), ("ned harlow", "show"))

    def test_pick_artist_track_playlist(self):
        res = {"artists": {"items": [{"name": "Daft Punk", "uri": "spotify:artist:dp"}]},
               "tracks": {"items": [tr("One More Time", ["Daft Punk"], "spotify:track:omt")]},
               "playlists": {"items": [None, {"name": "Jazz Vibes", "uri": "spotify:playlist:jv"}]}}
        self.assertEqual(sh.pick(res, "daft punk", None), ("spotify:artist:dp", "Daft Punk", True))
        self.assertEqual(sh.pick(res, "one more time by daft punk", None)[0], "spotify:track:omt")
        self.assertEqual(sh.pick(res, "jazz", None), ("spotify:playlist:jv", "the playlist Jazz Vibes", True))
        self.assertIsNone(sh.pick({}, "x", None))


class TestPlayback(Base):
    def test_play_query_targets_echo_device(self):
        res = {"artists": {"items": []}, "tracks": {"items": []},
               "playlists": {"items": [{"name": "Jazz Classics", "uri": "spotify:playlist:jc"}]}}
        f = self.http({("GET", "/search"): (200, res)})
        self.assertEqual(sh.play("some jazz"), "Playing the playlist Jazz Classics.")
        put = f.find("PUT", "/me/player/play")[0]
        self.assertIn("device_id=dev42", put[1])
        self.assertEqual(json.loads(put[2]), {"context_uri": "spotify:playlist:jc"})
        self.assertEqual(put[3]["Authorization"], "Bearer a1")
        self.assertIn("q=jazz", f.find("GET", "/search")[0][1])

    def test_play_track_uri_uses_uris(self):
        f = self.http()
        sh.play("spotify:track:xyz")
        self.assertEqual(json.loads(f.find("PUT", "/me/player/play")[0][2]), {"uris": ["spotify:track:xyz"]})

    def test_controls(self):
        f = self.http()
        self.assertEqual(sh.pause(), "Paused.")
        self.assertEqual(sh.resume(), "Resuming.")
        self.assertEqual(sh.next_track(), "Next song.")
        self.assertEqual(sh.previous_track(), "Going back.")
        self.assertEqual(sh.play(""), "Resuming.")
        for m, path in [("PUT", "/pause"), ("POST", "/next"), ("POST", "/previous")]:
            self.assertIn("device_id=dev42", f.find(m, path)[0][1])

    def test_device_offline(self):
        self.http({("GET", "/me/player/devices"): (200, {"devices": [{"id": "p", "name": "Pixel"}]})})
        with self.assertRaisesRegex(sh.SpotifyError, "not online"):
            sh.pause()

    def test_not_found(self):
        self.http({("GET", "/search"): (200, {})})
        with self.assertRaisesRegex(sh.SpotifyError, "couldn't find"):
            sh.play("zzqx")

    def test_errors_are_speakable(self):
        self.http({("PUT", "/me/player/pause"): (403, {"error": {"message": "Premium required"}})})
        with self.assertRaisesRegex(sh.SpotifyError, "Premium"):
            sh.pause()


class TestTokens(Base):
    def test_refresh_rotates_and_keeps_mode_600(self):
        sh._save_token({"refresh_token": "r1", "access_token": "old", "expires_at": 0})
        f = self.http({("POST", "accounts.spotify.com/api/token"):
                       (200, {"access_token": "a2", "expires_in": 3600, "refresh_token": "r2"})})
        sh.pause()
        form = f.find("POST", "/api/token")[0][2]
        self.assertEqual(form["grant_type"], "refresh_token")
        self.assertEqual(form["client_id"], "abc123")
        self.assertNotIn("client_secret", form)
        with open(sh.TOKEN_FILE) as fh:
            tok = json.load(fh)
        self.assertEqual((tok["access_token"], tok["refresh_token"]), ("a2", "r2"))
        self.assertEqual(stat.S_IMODE(os.stat(sh.TOKEN_FILE).st_mode), 0o600)

    def test_not_configured(self):
        os.remove(sh.APP_ENV)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SPOTIFY_CLIENT_ID", None)
            self.assertFalse(sh.configured())


class TestLocal(Base):
    def test_now_playing_local_first(self):
        state = {"playing": True, "track": {"name": "So What", "artists": "Miles Davis"}}
        f = self.http({("GET", "127.0.0.1:8791/state"): (200, state)})
        self.assertEqual(sh.now_playing(), "Playing So What by Miles Davis.")
        self.assertFalse(f.find("GET", "api.spotify.com"))

    def test_now_playing_api_fallback(self):
        cur = {"is_playing": False, "item": tr("Blue in Green", ["Miles Davis"], "spotify:track:b")}
        self.http({("GET", "127.0.0.1:8791/state"): (200, {"track": {}}),
                   ("GET", "/me/player/currently-playing"): (200, cur)})
        self.assertEqual(sh.now_playing(), "Paused on Blue in Green by Miles Davis.")

    def test_hold_release_never_raise(self):
        def boom(*a, **k):
            raise OSError("refused")
        with mock.patch.object(sh, "_http", boom):
            self.assertIsNone(sh.hold())
            sh.release()
            sh.pause_local()
        f = self.http({("POST", "127.0.0.1:8791/hold"): (200, {"was_playing": True})})
        self.assertTrue(sh.hold())


# ---------------------------------------------------------------- selection (parser, scorer, follow-ups)
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "spotify_search_fixtures.json")
with open(FIX) as _f:
    FIXTURES = json.load(_f)      # made-up answers in Spotify's format, see testdata/make_spotify_fixtures.py


def listener_query(utt):
    """What echo_listener's route() hands over today: lower case, digits and apostrophes gone."""
    import re
    words = " ".join(re.sub(r"[^a-z' ]", " ", utt.lower()).split()).replace("'", " ")
    return words[len("play "):]


def search_route(utt):
    """A FakeHTTP route answering /search with the made-up answers for this utterance."""
    import urllib.parse as up
    table = {(q, tp): js for q, tp, js in FIXTURES[utt]}

    def answer(url, data):
        qs = up.parse_qs(up.urlsplit(url).query)
        return 200, table.get((qs["q"][0], qs["type"][0]), {})
    return answer


class TestParse(unittest.TestCase):
    def p(self, q):
        r = sh.parse_request(q)
        return r.text, r.kind, r.mode

    def test_possessives_and_service_name(self):
        self.assertEqual(self.p("Marla Quill's podcast on Spotify"), ("marla quill", "show", None))
        self.assertEqual(self.p("marla quill s podcast on spotify"), ("marla quill", "show", None))
        self.assertEqual(self.p("olaf brandt s podcast on spotty fy"), ("olaf brandt", "show", None))

    def test_contractions_from_the_listener(self):
        self.assertEqual(sh.parse_request("don t stop believing").text, "dont stop believing")
        self.assertEqual(sh.parse_request("Don't Stop Believin'").text, "dont stop believin")

    def test_by_and_album(self):
        r = sh.parse_request("Hey Jude by the Beatles")
        self.assertEqual((r.title, r.artist, r.kind), ("hey jude", "the beatles", None))
        r = sh.parse_request("Come Together from the album Abbey Road")
        self.assertEqual((r.title, r.album, r.kind), ("come together", "abbey road", "track"))
        r = sh.parse_request("the album Rumours by Fleetwood Mac")
        self.assertEqual((r.title, r.artist, r.kind), ("rumours", "fleetwood mac", "album"))
        self.assertIsNone(sh.parse_request("stand by me").artist)       # not split
        self.assertEqual(sh.parse_request("Song 2 by Blur").title, "song 2")

    def test_artist_phrasings(self):
        for q in ("anything by Radiohead", "songs by Radiohead", "music by Radiohead", "Radiohead songs"):
            self.assertEqual(self.p(q)[:2], ("radiohead", "artist"), q)

    def test_genres_and_moods(self):
        self.assertEqual(self.p("some jazz"), ("jazz", "playlist", "genre"))
        self.assertEqual(self.p("something relaxing"), ("relaxing", "playlist", "genre"))
        self.assertEqual(self.p("music for studying"), ("studying", "playlist", "genre"))
        self.assertEqual(self.p("rainy day jazz"), ("rainy day jazz", "playlist", "genre"))
        self.assertNotEqual(self.p("queen")[2], "genre")

    def test_personal_radio_latest(self):
        self.assertEqual(self.p("my liked songs")[1], "collection")
        self.assertEqual(self.p("my favorite songs")[1], "collection")
        self.assertEqual(self.p("my discover weekly")[:2], ("discover weekly", "personal"))
        self.assertEqual(self.p("Beatles radio"), ("beatles", None, "radio"))
        self.assertEqual(self.p("songs like Radiohead"), ("radiohead", None, "radio"))
        r = sh.parse_request("the latest episode of the Ned Harlow Experience")
        self.assertEqual((r.text, r.kind, r.latest), ("the ned harlow experience", "show", True))
        r = sh.parse_request("the latest Garden Lab episode")
        self.assertEqual((r.text, r.latest), ("garden lab", True))

    def test_raw_transcript_restores_digits(self):
        self.assertEqual(sh._from_raw("Play Blink-182.", "blink"), "Blink-182")
        self.assertEqual(sh._from_raw("Play Maroon 5 on Spotify.", "maroon on spotify"), "Maroon 5 on Spotify")
        self.assertEqual(sh._from_raw("Play something else", "jazz"), "jazz")     # different words: keep

    def test_sim(self):
        self.assertEqual(sh._sim("led zeppelin", "led zeppelin"), 1.0)
        self.assertGreater(sh._sim(sh._key("led zep lin"), sh._key("Led Zeppelin")), 0.9)
        self.assertGreater(sh._sim(sh._key("jimmy hendricks"), sh._key("Jimi Hendrix")), 0.75)
        self.assertLess(sh._sim("marla quill", "darius rucker"), 0.7)
        self.assertEqual(sh._core_title("Hey Jude - Remastered 2015"), "hey jude")
        self.assertEqual(sh._core_title("Abbey Road (Remastered 2009)"), "abbey road")


class TestSelection(unittest.TestCase):
    """decide() on made-up search answers."""

    def decide(self, utt):
        R = sh.parse_request(sh._from_raw(utt, listener_query(utt)))
        plan = sh._search_plan(R)
        rec = FIXTURES[utt]
        self.assertEqual([(q, tp) for q, tp in plan], [(q, tp) for q, tp, _ in rec])   # same calls as recorded
        return sh.decide(R, [(i, js) for i, (_, _, js) in enumerate(rec)])

    def choice(self, utt):
        d = self.decide(utt)
        self.assertEqual(d["action"], "play", (utt, sh.question(d) if d["action"] == "ask" else ""))
        c = d["choice"]
        return c["type"], c["name"], (c["artists"] or [""])[0]

    def test_live_failure_named_podcast(self):
        self.assertEqual(self.choice("Play Marla Quill's podcast on Spotify.")[:2], ("show", "The Marla Quill Show"))

    def test_big_show_beats_novelty_song(self):
        self.assertEqual(self.choice("Play Call My Auntie.")[:2], ("show", "Call My Auntie"))
        self.assertEqual(self.choice("Play Marla Quill.")[:2], ("show", "The Marla Quill Show"))
        self.assertEqual(self.choice("Play the Notebook of a Baker.")[1], "The Notebook Of A Baker with Olaf Brandt")

    def test_song_everyone_covers_is_not_taken_for_a_podcast(self):
        d = self.decide("Play Hey Oh.")
        self.assertEqual(d["choice"]["type"], "track")
        self.assertEqual(d["choice"]["artists"][0], "Parkcast")

    def test_stt_errors(self):
        self.assertEqual(self.choice("Play cop her lan terns.")[:2], ("artist", "Copper Lanterns"))
        self.assertEqual(self.choice("Play Timmy Fendricks.")[:2], ("artist", "Timi Fendrix"))

    def test_song_by_artist_prefers_track_over_its_single(self):
        t = self.choice("Play Motel Arizona by the Falcons.")
        self.assertEqual((t[0], sh._core_title(t[1]), t[2]), ("track", "motel arizona", "Falcons"))
        t = self.choice("Play Blue Harbor by the Tin Foxes.")
        self.assertEqual((t[0], sh._core_title(t[1]), t[2]), ("track", "blue harbor", "The Tin Foxes"))

    def test_album_and_artist(self):
        t = self.choice("Play Mill Lane.")
        self.assertEqual((t[0], sh._core_title(t[1]), t[2]), ("album", "mill lane", "The Tin Foxes"))
        self.assertIn(self.choice("Play some Rob Farley.")[:2], [("artist", "Rob Farley"), ("artist", "Rob Farley & The Whalers")])

    def test_genre_takes_a_playlist(self):
        t = self.choice("Play some jazz.")
        self.assertEqual(t[0], "playlist")
        self.assertIn("jazz", t[1].lower())

    def test_asks_when_close(self):
        d = self.decide("Play Ned Harlow.")
        self.assertEqual(d["action"], "ask")
        self.assertEqual({o["type"] for o in d["options"]}, {"artist", "show"})
        self.assertEqual(sh.question(d), "Did you mean the artist Ned Harlow, or the podcast The Ned Harlow Experience?")
        d = self.decide("Play Glow.")
        self.assertEqual(d["action"], "ask")
        self.assertIn("Glow by Zanélle", sh.question(d))

    def test_low_match_asks_did_you_mean(self):
        R = sh.parse_request("zzqx flurb")
        d = sh.decide(R, [(0, {"artists": {"items": [{"name": "Florence + The Machine", "uri": "spotify:artist:f"}]}})])
        self.assertEqual(d["action"], "ask")
        self.assertTrue(sh.question(d).startswith("I'm not sure I got that. Did you mean"))


class TestFollowups(Base):
    def setUp(self):
        super().setUp()
        sh._fstate.update(last=None, pending=None)

    def fx_http(self, utt, extra=None):
        routes = {("GET", "/search"): search_route(utt),
                  ("GET", "/episodes"): (200, {"items": [{"uri": "spotify:episode:new1", "name": "Ep 1"}]}),
                  ("GET", "/v1/me"): (200, {"id": "user9"})}
        routes.update(extra or {})
        return self.http(routes)

    def played(self, f):
        return [json.loads(c[2]) for c in f.find("PUT", "/me/player/play")]

    def test_play_announces_and_plays_latest_episode(self):
        f = self.fx_http("Play Marla Quill's podcast on Spotify.")
        utt = "Play Marla Quill's podcast on Spotify."
        self.assertEqual(sh.play(listener_query(utt), raw=utt), "Playing The Marla Quill Show, the latest episode.")
        self.assertEqual(self.played(f), [{"uris": ["spotify:episode:new1"]}])
        self.assertIn("device_id=dev42", f.find("PUT", "/me/player/play")[0][1])

    def test_ask_then_answer_by_type(self):
        f = self.fx_http("Play Ned Harlow.")
        q = sh.play("ned harlow", raw="Play Ned Harlow.")
        self.assertTrue(q.startswith("Did you mean"))
        self.assertEqual(self.played(f), [])                      # nothing played on a question
        self.assertEqual(sh.pending(), "question")
        self.assertIsNone(sh.followup("turn on the kitchen light"))   # not an answer: not consumed
        self.assertEqual(sh.followup("the podcast"), "Playing The Ned Harlow Experience, the latest episode.")
        self.assertEqual(self.played(f), [{"uris": ["spotify:episode:new1"]}])
        self.assertEqual(sh.pending(), "correctable")

    def test_ask_answers_first_second_yes_no(self):
        self.fx_http("Play Ned Harlow.")
        sh.play("ned harlow", raw="Play Ned Harlow.")
        self.assertEqual(sh.followup("no"), "Okay.")
        self.assertIsNone(sh.pending())
        sh.play("ned harlow", raw="Play Ned Harlow.")
        self.assertEqual(sh.followup("Jarvis, the first one"), "Playing Ned Harlow.")

    def test_no_the_other_one_plays_next_candidate(self):
        f = self.fx_http("Play Hey Oh.")
        first = sh.play("hey oh", raw="Play Hey Oh.")
        if first.startswith("Did you mean"):
            first = sh.followup("the first one")
        self.assertTrue(first.startswith("Playing Hey Oh! by Parkcast"))
        second = sh.followup("no, the other one")
        self.assertTrue(second.startswith("Playing "))
        self.assertNotEqual(second, first)
        self.assertEqual(len(self.played(f)), 2)
        third = sh.followup("not that one")
        self.assertNotIn(third, (first, second))

    def test_no_i_meant_the_podcast(self):
        f = self.fx_http("Play Hey Oh.")
        r = sh.play("hey oh", raw="Play Hey Oh.")
        if r.startswith("Did you mean"):
            sh.followup("the song")
        self.assertEqual(sh.followup("no, I meant the podcast"), "Playing Hey OH, the latest episode.")

    def test_no_i_meant_new_query(self):
        f = self.fx_http("Play Hey Oh.", {("GET", "/search"): search_route("Play Mill Lane.")})
        sh._fstate["last"] = {"d": {"alts": [], "request": None}, "idx": 0, "t": time.time(), "tried": set()}
        self.assertTrue(sh.followup("no I meant mill lane").startswith("Playing the album Mill Lane"))

    def test_expired_and_idle_are_ignored(self):
        f = self.http()
        self.assertIsNone(sh.followup("no, the other one"))       # nothing pending: no network at all
        self.assertEqual(f.calls, [])
        sh._fstate["last"] = {"d": {"alts": []}, "idx": 0, "t": time.time() - 999, "tried": set()}
        self.assertIsNone(sh.followup("no, the other one"))

    def test_liked_songs_and_unsupported(self):
        f = self.http({("GET", "/v1/me"): (200, {"id": "user9"})})
        self.assertEqual(sh.play("my liked songs"), "Playing your Liked Songs.")
        self.assertEqual(self.played(f), [{"context_uri": "spotify:user:user9:collection"}])
        with self.assertRaises(sh.Unsupported):
            sh.play("my discover weekly")


if __name__ == "__main__":
    unittest.main()

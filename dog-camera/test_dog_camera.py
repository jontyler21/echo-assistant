#!/usr/bin/env python3
"""Tests for dog_camera: sessions, privacy transitions, retention, the recorder, the service logic and its HTTP status. No Home Assistant,
no camera. Run: python3 test_dog_camera.py"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dog_camera as dc  # noqa: E402
sys.path.insert(0, dc.PHONE_REMOTE)
import pr_core  # noqa: E402


class Sessions(unittest.TestCase):
    def test_a_detection_starts_a_session_and_ends_after_the_tail(self):
        s = dc.Sessions(tail_s=15)
        self.assertEqual(s.feed("pet", True, 100), [("start", "pet", 100)])
        self.assertEqual(s.feed("pet", True, 101), [])
        self.assertEqual(s.feed("pet", False, 110), [])
        self.assertEqual(s.tick(120), [])
        self.assertEqual(s.tick(125), [("end", "pet", 100)])
        self.assertEqual(s.tick(200), [])

    def test_a_short_gap_stays_one_session(self):
        s = dc.Sessions(tail_s=15)
        s.feed("pet", True, 0)
        s.feed("pet", False, 5)
        self.assertEqual(s.feed("pet", True, 12), [])            # back within the tail: same session
        s.feed("pet", False, 20)
        self.assertEqual(s.tick(36), [("end", "pet", 0)])

    def test_person_and_pet_overlap_and_others_are_ignored(self):
        s = dc.Sessions(tail_s=10)
        self.assertEqual(s.feed("person", True, 0), [("start", "person", 0)])
        self.assertEqual(s.feed("pet", True, 1), [])
        s.feed("person", False, 5)
        self.assertEqual(s.tick(30), [])                          # the dog is still in view
        s.feed("pet", False, 40)
        self.assertEqual(s.tick(50), [("end", "person", 0)])
        self.assertEqual(s.feed("cry", True, 60), [])


class Privacy(unittest.TestCase):
    def test_only_transitions_act(self):
        p = dc.PrivacyAuto()
        self.assertIsNone(p.update("HomeWifi"))                  # the first reading only sets the baseline
        self.assertIsNone(p.update("HomeWifi"))
        self.assertEqual(p.update("<not connected>"), "off")      # left: uncover the lens
        self.assertIsNone(p.update("<not connected>"))
        self.assertEqual(p.update("HomeWifi"), "on")             # came home: cover it

    def test_unknown_readings_change_nothing(self):
        p = dc.PrivacyAuto()
        p.update("HomeWifi")
        for s in ("unavailable", "unknown", None, ""):
            self.assertIsNone(p.update(s))
        self.assertIsNone(p.update("HomeWifi"))                  # still home: no repeat
        self.assertEqual(p.update("CoffeeShop"), "off")

    def test_presence(self):
        self.assertEqual((dc.presence("HomeWifi"), dc.presence("x"), dc.presence("unavailable")), ("home", "away", None))


class Retention(unittest.TestCase):
    def make(self, d, day, name, size, age_days):
        os.makedirs(os.path.join(d, day), exist_ok=True)
        p = os.path.join(d, day, name)
        with open(p, "wb") as f:
            f.write(b"x" * size)
        t = time.time() - age_days * 86400
        os.utime(p, (t, t))
        return p

    def test_old_and_oversize_clips_go_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as d:
            old = self.make(d, "2026-11-01", "010000-pet.mp4", 10, 20)
            a = self.make(d, "2026-12-10", "010000-pet.mp4", 600, 3)
            b = self.make(d, "2026-12-11", "010000-pet.mp4", 600, 2)
            c = self.make(d, "2026-12-12", "010000-pet.mp4", 600, 1)
            other = self.make(d, "2026-12-12", "notes.txt", 5000, 30)
            gone = dc.prune(d, time.time(), keep_days=14, keep_bytes=1500)
            self.assertEqual(sorted(gone), sorted([old, a]))      # 20 days old, then the oldest to get under 1500 bytes
            self.assertTrue(os.path.exists(b) and os.path.exists(c) and os.path.exists(other))
            self.assertFalse(os.path.exists(os.path.join(d, "2026-11-01")))      # the emptied day folder is removed

    def test_stale_recording_leftovers_go_but_a_live_one_stays(self):
        with tempfile.TemporaryDirectory() as d:
            dead = self.make(d, "2026-12-12", "010000-pet.part", 500, 0.5)       # half a day old: a crashed recording
            live = self.make(d, "2026-12-12", "020000-pet.part", 500, 0)         # being written now
            tmp = self.make(d, "2026-12-12", "010000-pet.live.ts", 500, 0.5)
            keep = self.make(d, "2026-12-12", "010000-pet.mp4", 500, 0.5)
            gone = dc.prune(d, time.time())
            self.assertEqual(sorted(gone), sorted([dead, tmp]))
            self.assertTrue(os.path.exists(live) and os.path.exists(keep))

    def test_missing_folder_is_fine(self):
        self.assertEqual(dc.prune("/nonexistent/dog-clips", time.time()), [])


class FakeProc:
    def __init__(self, out=None, write=0):
        self.out, self.stdin, self.rc = out, self, None
        self.sent = b""
        if out and write:
            with open(out, "wb") as f:
                f.write(b"v" * write)

    def write(self, b):
        self.sent += b
        self.rc = 0

    def flush(self):
        pass

    def poll(self):
        return self.rc

    def wait(self, timeout=None):
        self.rc = 0 if self.rc is None else self.rc
        return self.rc

    def terminate(self):
        self.rc = -15

    kill = terminate


class Rec(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir, self.now, self.size = t.name, [1000.0], [50000]
        self.cmds = []

        def popen(cmd, **kw):
            self.cmds.append(cmd)
            return FakeProc(cmd[-1], self.size[0])
        self.rec = dc.Recorder(lambda: "rtsp://127.0.0.1:18554/cam", self.dir, popen=popen, clock=lambda: self.now[0], log=lambda m: None)

    def test_records_then_keeps_a_real_clip(self):
        self.assertTrue(self.rec.start("pet"))
        self.assertFalse(self.rec.start("pet"))                   # one at a time
        cmd = self.cmds[0]
        self.assertIn("rtsp://127.0.0.1:18554/cam", cmd)
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")        # no re-encoding
        self.assertTrue(cmd[-1].endswith(".part"))
        self.assertEqual(os.stat(os.path.dirname(cmd[-1])).st_mode & 0o777, 0o700)
        self.now[0] += 30
        final = self.rec.finish()
        self.assertTrue(final.endswith("-pet.mp4") and os.path.exists(final))
        self.assertEqual(os.stat(final).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(final[:-4] + ".part"))
        self.assertIsNone(self.rec.finish())

    def test_a_too_short_clip_is_dropped(self):
        self.rec.start("pet")
        self.now[0] += 2
        self.assertIsNone(self.rec.finish())
        self.assertEqual([n for _r, _d, fs in os.walk(self.dir) for n in fs], [])

    def test_an_empty_file_is_dropped(self):
        self.size[0] = 100
        self.rec.start("person")
        self.now[0] += 30
        self.assertIsNone(self.rec.finish())


class PreRollTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = os.path.join(t.name, "pre")
        self.clips = os.path.join(t.name, "clips")
        self.now = [1000.0]
        self.cmds, self.logs = [], []
        self.pre = dc.PreRoll(lambda: "rtsp://x/cam", self.dir, popen=self._popen, clock=lambda: self.now[0], log=self.logs.append)
        self.pre._prepare()

    def _popen(self, cmd, **kw):
        self.cmds.append(cmd)
        return FakeProc(cmd[-1], 50000) if cmd[-1].endswith((".join", ".live.ts")) else FakeProc()

    def seg(self, n, end, size=1000):
        p = os.path.join(self.dir, f"seg{n}.ts")
        with open(p, "wb") as f:
            f.write(b"t" * size)
        os.utime(p, (end, end))

    def test_nothing_is_opened_while_the_camera_is_asleep(self):
        """privacy mode / paused: no ffmpeg, so go2rtc is not asked to reach a camera that is not serving (it logged ~1300 timeouts an hour)"""
        import time
        awake = [False]
        pre = dc.PreRoll(lambda: "rtsp://x/cam", self.dir, popen=self._popen, clock=time.time, log=self.logs.append,
                         active_fn=lambda: awake[0])
        pre.start()
        time.sleep(0.3)
        self.assertEqual([c for c in self.cmds if "segment" in c], [])
        pre.stop()

    def test_camera_ready_follows_privacy_and_pause(self):
        svc = dc.Dogcam(lambda *a, **k: None, None, clock=lambda: 1000.0, log=lambda m: None)
        svc.camera_state, svc.paused = "idle", False
        self.assertFalse(svc.camera_ready())                 # no phone reading yet: counts as someone home
        svc.on_state(dc.ENT["phone"], "<not connected>")
        self.assertTrue(svc.camera_ready())
        svc.camera_state = "unavailable"          # privacy mode
        self.assertFalse(svc.camera_ready())
        svc.camera_state, svc.paused = "idle", True
        self.assertFalse(svc.camera_ready())
        svc.camera_state, svc.paused = "unknown", False      # not heard yet: do not block the start-up
        self.assertTrue(svc.camera_ready())
        svc.on_state(dc.ENT["phone"], dc.HOME_SSID)          # the phone got home: no stream
        self.assertFalse(svc.camera_ready())

    def test_the_command_copies_into_a_wrapping_ring_in_a_700_folder(self):
        cmd = dc.preroll_cmd("rtsp://x/cam", self.dir)
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")
        self.assertIn("-segment_wrap", cmd)
        self.assertEqual(cmd[cmd.index("-f", cmd.index("-c")) + 1], "segment")
        self.assertTrue(cmd[-1].startswith(self.dir))
        self.assertEqual(os.stat(self.dir).st_mode & 0o777, 0o700)

    def test_it_takes_the_newest_complete_segments_not_the_one_being_written(self):
        for n, end in enumerate((984, 988, 992, 996, 1000)):
            self.seg(n, end)
        got = self.pre.select(1001)
        self.assertEqual([m for m, _p in got], [984, 988, 992, 996])         # seg4 (1000) is still being written
        held = self.pre.take(1001)
        self.assertEqual(len(held), 4)
        self.assertTrue(all(h.startswith(self.pre.hold) and os.path.getsize(h) == 1000 for h in held))

    def test_nothing_when_empty_stale_or_only_one_file(self):
        self.assertEqual(self.pre.select(1000), [])
        self.seg(0, 999)
        self.assertEqual(self.pre.select(1000), [])               # one file: it is the one being written
        for n, end in enumerate((900, 904, 908)):
            self.seg(n, end)
        self.assertEqual(self.pre.select(1000), [])               # the ffmpeg stopped long ago: the buffer is dead

    def test_segments_before_the_last_clip_ended_are_not_reused(self):
        for n, end in enumerate((984, 988, 992, 996, 1000)):
            self.seg(n, end)
        self.assertEqual([m for m, _p in self.pre.select(1001, min_end=994)], [996])

    def test_a_dead_ffmpeg_is_restarted_with_growing_pauses(self):
        runs = []

        def popen(cmd, **kw):
            runs.append(cmd)
            p = FakeProc()
            p.rc = 1                                              # dies at once
            return p
        self.pre.popen = popen
        waits = []
        self.pre.stop_ev.wait = lambda t=None: (waits.append(t), len(waits) >= 8 and self.pre.stop_ev.set())[1]
        self.pre._loop()
        self.assertGreaterEqual(len(runs), 3)
        pauses = [w for w in waits if w != 1.0]
        self.assertEqual(pauses[:5], [10.0, 20.0, 40.0, 60.0, 60.0])

    def test_an_address_that_fails_is_retried_not_raised(self):
        def bad():
            raise OSError("go2rtc does not have the camera")
        self.pre.address_fn = bad
        self.assertEqual(self.pre._cycle(), 0.0)
        self.assertTrue(any("could not start" in m for m in self.logs))

    def test_stop_ends_the_ffmpeg_and_removes_the_folder(self):
        proc = FakeProc()
        proc.rc = None
        self.pre.proc = proc
        self.pre.stop()
        self.assertEqual(proc.rc, -15)
        self.assertFalse(os.path.exists(self.dir))

    def rec(self):
        return dc.Recorder(lambda: "rtsp://x/cam", self.clips, popen=self._rec_popen, clock=lambda: self.now[0], log=self.logs.append,
                           preroll=self.pre)

    def _rec_popen(self, cmd, **kw):
        self.cmds.append(cmd)
        return FakeProc(cmd[-1], 50000)

    def test_a_clip_gets_the_pre_roll_joined_in_front(self):
        for n, end in enumerate((984, 988, 992, 996, 1000)):
            self.seg(n, end)
        self.now[0] = 1001.0
        rec = self.rec()
        rec.start("pet")
        self.assertEqual(len(rec.pre), 4)
        held = list(rec.pre)
        self.now[0] += 30
        final = rec.finish()
        self.assertTrue(final.endswith("-pet.mp4") and os.path.exists(final))
        self.assertEqual(os.stat(final).st_mode & 0o777, 0o600)
        concat = [c for c in self.cmds if "concat" in c][0]
        self.assertIn("copy", concat)
        self.assertFalse(any(os.path.exists(h) for h in held))     # held segments cleaned
        self.assertEqual([f for f in os.listdir(os.path.dirname(final)) if not f.endswith("-pet.mp4")], [])
        self.assertIsNone(rec.finish())
        self.now[0] += 1
        rec.start("pet")                                           # the next clip must not reuse the first one's segments
        self.assertEqual(rec.pre, [])

    def test_a_bark_clip_takes_a_longer_pre_roll(self):
        for n in range(dc.PREROLL_WRAP):
            self.seg(n, 970 + 2 * n)                               # a full ring: 16 segments ending 970..1000
        self.now[0] = 1001.0
        rec = self.rec()
        rec.start("bark", pre_n=dc.PREROLL_TAKE_BARK)
        self.assertEqual(len(rec.pre), dc.PREROLL_TAKE_BARK)       # 15 complete (the newest is still being written), 14 taken
        self.assertTrue(rec.final.endswith("-bark.mp4"))
        final = rec.final
        self.now[0] += 31
        self.assertEqual(rec.finish(), final)                      # saved under the name the alert was given
        self.assertTrue(os.path.exists(final))
        rec2 = self.rec()
        for n in range(dc.PREROLL_WRAP):
            self.seg(n, 1010 + 2 * n)
        self.now[0] = 1041.0
        rec2.start("pet")
        self.assertEqual(len(rec2.pre), dc.PREROLL_TAKE)           # a detection clip keeps the short pre-roll

    def test_an_empty_buffer_falls_back_to_the_old_path_with_a_log_line(self):
        rec = self.rec()
        rec.start("pet")
        self.assertEqual(rec.pre, [])
        self.assertTrue(any("no pre-roll" in m for m in self.logs))
        self.now[0] += 30
        final = rec.finish()
        self.assertTrue(final and os.path.exists(final))
        self.assertFalse(any("concat" in c for c in self.cmds))

    def test_a_failed_join_keeps_the_live_clip(self):
        for n, end in enumerate((984, 988, 992, 996, 1000)):
            self.seg(n, end)
        self.now[0] = 1001.0

        def popen(cmd, **kw):
            self.cmds.append(cmd)
            if "concat" in cmd:
                p = FakeProc()
                p.rc = 1
                return p
            return FakeProc(cmd[-1], 50000)
        rec = self.rec()
        rec.popen = popen
        rec.start("pet")
        self.now[0] += 30
        final = rec.finish()
        self.assertTrue(final and os.path.exists(final))
        self.assertTrue(any("join failed" in m for m in self.logs))
        self.assertEqual([f for f in os.listdir(os.path.dirname(final)) if not f.endswith("-pet.mp4")], [])

    def test_a_too_short_clip_drops_its_held_segments(self):
        for n, end in enumerate((984, 988, 992, 996, 1000)):
            self.seg(n, end)
        self.now[0] = 1001.0
        rec = self.rec()
        rec.start("pet")
        self.now[0] += 2
        self.assertIsNone(rec.finish())
        self.assertEqual(os.listdir(self.pre.hold), [])

    def test_the_flag(self):
        for v, want in (("0", False), ("off", False), ("1", True), (None, True)):
            old = os.environ.pop("DOGCAM_PREROLL", None)
            try:
                if v is not None:
                    os.environ["DOGCAM_PREROLL"] = v
                self.assertEqual(dc.preroll_enabled(), want)
            finally:
                os.environ.pop("DOGCAM_PREROLL", None)
                if old is not None:
                    os.environ["DOGCAM_PREROLL"] = old


class FakeRecorder:
    def __init__(self):
        self.started, self.finished, self.proc = [], 0, None

    def recording(self):
        return self.proc is not None

    folder = "/clips"
    kind = final = None

    def start(self, kind, pre_n=None):
        self.started.append(kind)
        self.pre_n = pre_n
        self.proc = object()
        self.kind, self.final = kind, f"/clips/2026-12-17/101010-{kind}.mp4"
        return True

    def finish(self):
        self.finished += 1
        self.proc = self.kind = self.final = None


class Service(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self._state = dc.STATE
        dc.STATE = os.path.join(t.name, "state.json")
        self.addCleanup(lambda: setattr(dc, "STATE", self._state))
        self.t, self.ha_calls, self.notes = [1000.0], [], []
        self.rec = FakeRecorder()
        self.svc = dc.Dogcam(lambda path, data=None: self.ha_calls.append((path, data)), self.rec, clock=lambda: self.t[0], log=lambda m: None,
                             notify=lambda title, msg: self.notes.append(title))
        self.svc.phones = {p: "<not connected>" for p in dc.AWAY_PHONES}      # everyone out (bark clips need that)

    def pet(self, on):
        self.svc.on_state(dc.ENT["pet"], "on" if on else "off")

    def test_a_detection_records_and_the_tail_ends_the_clip(self):
        self.pet(True)
        self.assertEqual(self.rec.started, ["pet"])
        self.t[0] += 10
        self.pet(False)
        self.t[0] += 16
        self.svc.tick()
        self.assertEqual(self.rec.finished, 1)

    def test_the_stream_drops_and_the_camera_does_not_come_back_at_once(self):
        """It ended the whole service: the error came out of tick()."""
        self.pet(True)
        good, tries = self.rec.start, []

        def no_camera(kind, pre_n=None):
            tries.append(self.t[0])
            raise OSError("go2rtc does not have the camera")
        self.rec.start, self.rec.recording = no_camera, lambda: False      # ffmpeg ended, proc is still there
        for _ in range(60):
            self.svc.tick()
            self.t[0] += 1
        self.assertGreater(len(tries), 1)                                   # it tries again
        self.assertLess(len(tries), 10)                                     # but not every second
        del self.rec.recording
        self.rec.start = good
        for _ in range(dc.RETRY_S + 1):
            self.svc.tick()
            self.t[0] += 1
        self.assertEqual(self.rec.started, ["pet", "pet"])
        self.assertTrue(self.rec.recording())

    def test_a_sensor_that_goes_away_ends_the_session(self):
        for gone in ("unavailable", "unknown"):
            self.pet(True)
            self.svc.on_state(dc.ENT["pet"], gone)             # the lens cover closed while the dog was in view
            self.t[0] += dc.TAIL_S + 1
            self.svc.tick()
            self.assertIsNone(self.svc.sessions.active, gone)
            self.assertFalse(self.rec.recording())

    def test_watching_again_while_the_dog_is_in_view_records_again(self):
        self.pet(True)
        self.svc.set_paused(True)
        self.svc.tick()
        self.assertEqual((self.rec.recording(), self.rec.started), (False, ["pet"]))
        self.svc.set_paused(False)
        self.svc.tick()
        self.assertEqual((self.rec.recording(), self.rec.started), (True, ["pet", "pet"]))

    def test_the_end_of_a_session_does_not_cut_a_bark_clip(self):
        self.assertTrue(self.svc.bark_clip())
        self.pet(True)
        self.pet(False)
        self.t[0] += dc.TAIL_S + 1
        self.assertLess(self.t[0], self.svc.bark_until)
        self.svc.tick()
        self.assertEqual((self.rec.finished, self.rec.kind), (0, "bark"))
        self.t[0] = self.svc.bark_until
        self.svc.tick()
        self.assertFalse(self.rec.recording())

    def test_status_matches_what_the_dog_tab_reads(self):
        self.svc.on_state(dc.ENT["camera"], "idle")
        self.pet(True)
        v = pr_core.dog_view(self.svc.status())
        self.assertEqual((v["ok"], v["visible"], v["camera_ok"], v["paused"]), (True, True, True, False))
        self.assertTrue(v["last_seen"])
        self.pet(False)
        self.assertFalse(pr_core.dog_view(self.svc.status())["visible"])
        self.svc.on_state(dc.ENT["camera"], "unavailable")
        self.assertFalse(pr_core.dog_view(self.svc.status())["camera_ok"])

    def test_alerts_only_when_the_phone_is_away_and_not_too_often(self):
        self.svc.on_state(dc.ENT["phone"], "HomeWifi")
        self.pet(True)
        self.assertEqual(self.notes, [])                           # home: no alert (the clip is still saved)
        self.assertEqual(self.rec.started, ["pet"])
        self.pet(False)
        self.t[0] += 20
        self.svc.tick()
        self.svc.on_state(dc.ENT["phone"], "<not connected>")
        self.pet(True)
        self.assertEqual(self.notes, ["The dog is in view"])
        self.pet(False)
        self.t[0] += 20
        self.svc.tick()
        self.pet(True)                                             # within 10 minutes: no second alert
        self.assertEqual(len(self.notes), 1)
        self.pet(False)
        self.t[0] += 20 + dc.NOTIFY_GAP_S
        self.svc.tick()
        self.pet(True)
        self.assertEqual(len(self.notes), 2)

    def test_a_person_gets_a_clip_but_no_alert_by_default(self):
        self.svc.on_state(dc.ENT["phone"], "<not connected>")
        self.svc.on_state(dc.ENT["person"], "on")
        self.assertEqual((self.rec.started, self.notes), (["person"], []))

    def test_privacy_follows_the_phone(self):
        self.svc.on_state(dc.ENT["phone"], "<not connected>")      # baseline
        self.svc.on_state(dc.ENT["phone"], "HomeWifi")
        self.assertEqual(self.ha_calls[-1], ("/api/services/switch/turn_on", {"entity_id": dc.ENT["privacy"]}))
        self.svc.on_state(dc.ENT["phone"], "unavailable")
        self.assertEqual(len(self.ha_calls), 1)
        self.svc.on_state(dc.ENT["phone"], "<not connected>")
        self.assertEqual(self.ha_calls[-1], ("/api/services/switch/turn_off", {"entity_id": dc.ENT["privacy"]}))

    def test_a_failing_privacy_call_does_not_raise(self):
        def boom(path, data=None):
            raise OSError("down")
        svc = dc.Dogcam(boom, self.rec, clock=lambda: self.t[0], log=lambda m: None)
        svc.on_state(dc.ENT["phone"], "<not connected>")
        svc.on_state(dc.ENT["phone"], "HomeWifi")

    def test_paused_means_no_clips_and_no_alerts_but_status_still_updates(self):
        self.svc.on_state(dc.ENT["phone"], "<not connected>")
        self.svc.set_paused(True)
        self.pet(True)
        self.assertEqual((self.rec.started, self.notes), ([], []))
        self.assertTrue(self.svc.status()["state"]["dog_visible"])
        self.assertTrue(self.svc.status()["paused"])
        svc2 = dc.Dogcam(lambda *a, **k: None, None, clock=lambda: self.t[0], log=lambda m: None)
        self.assertTrue(svc2.paused)                                # kept across a restart

    def test_a_recording_that_ends_by_itself_restarts_while_the_dog_is_still_there(self):
        self.pet(True)
        self.rec.proc = None                                       # ffmpeg exited (the length cap)
        self.rec.started.clear()
        self.rec.proc = FakeProc()
        self.rec.proc.rc = 0
        self.rec.recording = lambda: False
        self.svc.tick()
        self.assertEqual(self.rec.started, ["pet"])

    def test_a_bark_clip_records_with_the_long_pre_roll_and_ends_after_its_tail(self):
        self.assertEqual(self.svc.bark_clip(), "2026-12-17/101010-bark.mp4")
        self.assertEqual((self.rec.started, self.rec.pre_n), (["bark"], dc.PREROLL_TAKE_BARK))
        self.t[0] += dc.BARK_TAIL_S - 1
        self.svc.tick()
        self.assertEqual(self.rec.finished, 0)
        self.t[0] += 1
        self.svc.tick()
        self.assertEqual(self.rec.finished, 1)

    def test_a_second_bark_alert_extends_the_same_clip(self):
        self.svc.bark_clip()
        self.t[0] += 20
        self.assertEqual(self.svc.bark_clip(), "2026-12-17/101010-bark.mp4")
        self.assertEqual(self.rec.started, ["bark"])
        self.t[0] += dc.BARK_TAIL_S - 1                             # 49 s after the first ask: still recording
        self.svc.tick()
        self.assertEqual(self.rec.finished, 0)
        self.t[0] += 1
        self.svc.tick()
        self.assertEqual(self.rec.finished, 1)

    def test_no_bark_clip_while_a_phone_is_home_or_unknown(self):
        for state in (dc.HOME_SSID, "unavailable", None):
            self.svc.phones[dc.ENT["phone"]] = state
            self.assertIsNone(self.svc.bark_clip())
        self.assertEqual(self.rec.started, [])
        self.svc.on_state(dc.ENT["phone"], "Starbucks")      # readings come in through on_state
        self.assertTrue(self.svc.all_away())
        self.assertEqual(self.svc.bark_clip(), "2026-12-17/101010-bark.mp4")

    def test_every_listed_phone_must_be_away(self):
        old = dc.AWAY_PHONES
        self.addCleanup(setattr, dc, "AWAY_PHONES", old)
        dc.AWAY_PHONES = (dc.ENT["phone"], "sensor.second_phone_ssid")
        self.svc.phones = {dc.ENT["phone"]: "<not connected>"}
        self.assertFalse(self.svc.all_away())                  # the second phone has not been heard from
        self.svc.on_state("sensor.second_phone_ssid", dc.HOME_SSID)
        self.assertIsNone(self.svc.bark_clip())
        self.svc.on_state("sensor.second_phone_ssid", "Not Connected")
        self.assertTrue(self.svc.all_away())
        self.assertIsNotNone(self.svc.bark_clip())
        self.assertTrue(self.svc.health()["all_away"])

    def test_no_bark_clip_while_paused(self):
        self.svc.set_paused(True)
        self.assertIsNone(self.svc.bark_clip())
        self.assertEqual(self.rec.started, [])

    def test_a_bark_during_a_detection_clip_gets_that_clip(self):
        self.pet(True)
        self.assertEqual(self.svc.bark_clip(), "2026-12-17/101010-pet.mp4")
        self.assertEqual(self.rec.started, ["pet"])
        self.t[0] += dc.BARK_TAIL_S + 1
        self.svc.tick()
        self.assertEqual(self.rec.finished, 0)                     # the detection's own session decides when it ends

    def test_triggers_can_be_turned_off(self):
        import subprocess
        here = os.path.dirname(os.path.abspath(__file__))
        code = "import sys; sys.path.insert(0, %r); import dog_camera as d; print(d.TRIGGERS, d.Sessions().triggers)" % here
        out = lambda v: subprocess.run([sys.executable, "-I", "-c", code], env=dict(os.environ, DOGCAM_TRIGGERS=v),  # noqa: E731
                                       capture_output=True, text=True).stdout.strip()
        self.assertEqual(out(""), "() ()")
        self.assertEqual(out("pet,person"), "('pet', 'person') ('pet', 'person')")
        self.assertEqual(out("pet,bogus"), "('pet',) ('pet',)")

    def test_http_clip(self):
        srv = dc.ThreadingHTTPServer(("127.0.0.1", 0), dc.make_handler(self.svc))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        req = lambda: urllib.request.Request(base + "/clip", data=b"{}", method="POST")      # noqa: E731
        self.assertEqual(json.load(urllib.request.urlopen(req())), {"name": "2026-12-17/101010-bark.mp4"})
        self.svc.set_paused(True)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req())
        self.assertEqual(e.exception.code, 409)

    def test_a_website_is_refused(self):
        srv = dc.ThreadingHTTPServer(("127.0.0.1", 0), dc.make_handler(self.svc))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        for path, data in (("/watch", b'{"on": false}'), ("/clip", b"{}"), ("/status", None)):
            for headers in ({"Origin": "https://site.example"}, {"Origin": "null"}, {"Host": f"site.example:{port}"}, {"Host": "["}):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers)
                with self.assertRaises(urllib.error.HTTPError) as e:
                    urllib.request.urlopen(req)
                self.assertEqual(e.exception.code, 403, (path, headers))
        self.assertFalse(self.svc.paused)

    def test_http_status_and_pause(self):
        srv = dc.ThreadingHTTPServer(("127.0.0.1", 0), dc.make_handler(self.svc))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        self.assertEqual(json.load(urllib.request.urlopen(base + "/status"))["paused"], False)
        req = urllib.request.Request(base + "/watch", data=b'{"on": false}', method="POST")
        self.assertEqual(json.load(urllib.request.urlopen(req))["paused"], True)
        self.assertTrue(self.svc.paused)
        bad = urllib.request.Request(base + "/watch", data=b'{"on": "yes"}', method="POST")
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(bad)
        self.assertIn("ws", json.load(urllib.request.urlopen(base + "/health")))


class ProbeSize(unittest.TestCase):
    def test_probe_size_fits_a_main_stream_keyframe(self):
        for cmd in (dc.ffmpeg_cmd("rtsp://x/y", "/tmp/o.part"), dc.preroll_cmd("rtsp://x/y", "/tmp/ring")):
            self.assertGreaterEqual(int(cmd[cmd.index("-probesize") + 1]), 1000000)


if __name__ == "__main__":
    unittest.main()

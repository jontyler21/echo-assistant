#!/usr/bin/env python3
"""Tests for the post-wake verify + Wake-on-LAN in echo_tv.py. Run: python3 test_tv_verify.py
Stubbed HA state and stubbed UDP socket: no network, no real magic packet ever leaves the host."""
import os
import socket
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_tv as et  # noqa: E402

T, O, B = [et.TCL], [et.ONN], [et.TCL, et.ONN]


def _no_real_wol(mac, *a, **k):
    raise AssertionError("real send_wol called in a test")


_orig_send_wol = et.send_wol
et.send_wol = _no_real_wol  # belt and braces: the TV() default wol resolves echo_tv.send_wol late


class HA:
    """Scripted states. script[ent] = list of states returned per read (last one repeats); 'RAISE' = read fails.
    on_after_wol[ent] = n: after the WoL stub fires for ent, state turns 'on' at the n-th read."""

    def __init__(self, script, on_after_wol=None, service_fail=False):
        self.script, self.on_after_wol = script, on_after_wol or {}
        self.reads, self.calls, self.wols, self.service_fail = {}, [], [], service_fail
        self.after, self.t, self.wol_log = {}, 0, []  # wol_log: (mac, seconds slept so far, HA calls made so far)

    def wol(self, mac):
        self.wols.append(mac)
        self.wol_log.append((mac, self.t, len(self.calls)))
        for ent, m in et.WOL_MACS.items():
            if m == mac and ent in self.on_after_wol:
                self.after[ent] = 0

    def state(self, ent):
        if ent in self.after:
            self.after[ent] += 1
            if self.after[ent] >= self.on_after_wol[ent]:
                return {"state": "on", "attributes": {"current_activity": et.YT_APP}}
        seq = self.script.get(ent, ["on"])
        i = self.reads.get(ent, 0)
        self.reads[ent] = i + 1
        st = seq[min(i, len(seq) - 1)]
        if st == "RAISE":
            raise RuntimeError("read failed")
        return {"state": st, "attributes": {"current_activity": et.YT_APP}}

    def service(self, d, s, data, response=False):
        self.calls.append((d, s, dict(data)))
        if self.service_fail:
            raise RuntimeError("HA refused")


def tv(ha, verify=True):
    logs, sleeps = [], []

    def sleep(s):
        sleeps.append(s)
        ha.t += s
    t = et.TV(ha, log=logs.append, sleep=sleep, wol=ha.wol, verify=verify)
    return t, logs, sleeps


class Verify(unittest.TestCase):
    def test_on_first_try(self):
        ha = HA({et.TCL: ["off", "off", "off", "on"]})  # 1st read = command-time state check
        t, logs, sleeps = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual(ha.wols, [])
        self.assertEqual(sum(sleeps), 2)
        self.assertIn("tv verify: living_room_tv woke_first_try after 2s", logs)

    def test_already_on_no_wait(self):
        ha = HA({})
        t, logs, sleeps = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual((sleeps, ha.wols), ([], []))

    def test_off_state_keeps_old_order(self):  # reachable `off`: turn_on first, WoL only after 15 s
        for st in ("off", "standby"):
            ha = HA({et.TCL: [st]}, on_after_wol={et.TCL: 3})
            t, logs, sleeps = tv(ha)
            self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.", st)
            self.assertEqual(ha.wol_log, [("02:00:00:00:00:10", 15, 1)], st)  # after the turn_on and 15 s
            self.assertEqual(ha.reads[et.TCL], 1 + 16 + 2, st)  # command-time read, 0..15 s polls, 2 not-on after WoL
            self.assertEqual(sum(sleeps), 15 + 2, st)
            self.assertIn("tv verify: living_room_tv woke_wol after 2s", logs, st)

    def test_unavailable_wol_at_t0(self):  # the 2026-11-30 case: packet at once, with the turn_on, not after 15 s
        ha = HA({et.TCL: ["unavailable"]}, on_after_wol={et.TCL: 4})
        t, logs, sleeps = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual(ha.wol_log, [("02:00:00:00:00:10", 0, 0)])  # t=0, before any sleep
        self.assertEqual(ha.calls, [("remote", "turn_on", {"entity_id": et.TCL})])
        self.assertEqual(sum(sleeps), 3)
        self.assertIn("tv verify: living_room_tv woke_wol_immediate after 3s", logs)

    def test_unavailable_still_fails_two_packets(self):
        for st in ("unavailable", "unknown", "RAISE"):
            ha = HA({et.TCL: [st]})
            t, logs, sleeps = tv(ha)
            self.assertEqual(t.handle("tv.power_on", {"targets": T}), "The TV did not wake.", st)
            self.assertEqual([(m, s) for m, s, _ in ha.wol_log], [("02:00:00:00:00:10", 0), ("02:00:00:00:00:10", 15)], st)
            self.assertEqual(sum(sleeps), 30, st)
            self.assertIn("tv verify: living_room_tv failed", logs, st)

    def test_unavailable_woke_by_second_packet(self):
        class HA2(HA):  # the 1st packet (t=0) does nothing; the 2nd wakes it at the next read
            def wol(self, mac):
                HA.wol(self, mac)
                if len(self.wols) == 1:
                    self.after.clear()
        ha = HA2({et.TCL: ["unavailable"]}, on_after_wol={et.TCL: 1})
        t, logs, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual([s for _, s, _ in ha.wol_log], [0, 15])
        self.assertIn("tv verify: living_room_tv woke_wol after 0s", logs)

    def test_both_tvs_mixed_states(self):  # TCL unavailable -> packet now; onn off -> old order
        ha = HA({et.TCL: ["unavailable"], et.ONN: ["off", "off", "off", "on"]}, on_after_wol={et.TCL: 3})
        t, logs, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": B}), "Okay.")
        self.assertEqual(ha.wol_log, [("02:00:00:00:00:10", 0, 0)])  # no packet for the onn
        self.assertEqual([c[2]["entity_id"] for c in ha.calls], [et.TCL, et.ONN])
        self.assertIn("tv verify: living_room_tv woke_wol_immediate after 2s", logs)
        self.assertIn("tv verify: tv_box woke_first_try after 2s", logs)
        ha = HA({et.TCL: ["unavailable"], et.ONN: ["unavailable"]}, on_after_wol={et.TCL: 2, et.ONN: 2})
        t, logs, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": B}), "Okay.")
        self.assertEqual([(m, s) for m, s, _ in ha.wol_log], [("02:00:00:00:00:10", 0), ("02:00:00:00:00:20", 0)])

    def test_onn_unavailable_youtube_keys_after_on(self):
        ha = HA({et.ONN: ["unavailable"]}, on_after_wol={et.ONN: 3})
        t, logs, _ = tv(ha)
        self.assertEqual(t.handle("tv.youtube", {"targets": O}), "Okay.")
        self.assertEqual(ha.wol_log[0][1:], (0, 0))
        keys = [i for i, c in enumerate(ha.calls) if c[1] == "send_command"]
        self.assertEqual(len(keys), 7)
        self.assertEqual(ha.calls[0], ("remote", "turn_on", {"entity_id": et.ONN}))
        self.assertIn("tv verify: tv_box woke_wol_immediate after 2s", logs)

    def test_youtube_tcl_relaunch_after_immediate_wol(self):
        ha = HA({et.TCL: ["unavailable"]}, on_after_wol={et.TCL: 4})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.youtube", {"targets": T}), "Okay.")
        yt = {"entity_id": et.TCL, "activity": et.YT_URL}
        self.assertEqual(ha.calls, [("remote", "turn_on", yt), ("remote", "turn_on", yt)])

    def test_flag_off_unavailable_no_wol(self):
        ha = HA({et.TCL: ["unavailable"]})
        t, _, sleeps = tv(ha, verify=False)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual((ha.wols, sleeps, ha.reads), ([], [], {}))
        self.assertEqual(ha.calls, [("remote", "turn_on", {"entity_id": et.TCL})])

    def test_resend_turn_on_when_reachable_but_off(self):  # 2026-12-03: deep sleep, WoL only brings the TV to `off`
        class Deep(HA):  # unavailable for 20 s, then `off`; `on` only 27 s after a turn_on sent while reachable
            on_at = None

            def state(self, ent):
                if self.on_at is not None and self.t >= self.on_at:
                    return {"state": "on", "attributes": {}}
                return {"state": "unavailable" if self.t < 20 else "off", "attributes": {}}

            def service(self, d, s, data, response=False):
                HA.service(self, d, s, data)
                if self.t >= 20:
                    self.on_at = self.t + 27
        ha = Deep({})
        t, logs, sleeps = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual(ha.calls, [("remote", "turn_on", {"entity_id": et.TCL})] * 2)  # exactly one resend
        self.assertIn("tv: living_room_tv reachable but off, turn_on sent again", logs)

    def test_never_on(self):
        ha = HA({et.TCL: ["off"]})
        t, logs, sleeps = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "The TV did not wake.")
        self.assertEqual(ha.wols, ["02:00:00:00:00:10"])
        self.assertEqual(sum(sleeps), 30)
        self.assertIn("tv verify: living_room_tv failed", logs)

    def test_unavailable_and_read_fail_are_not_on(self):
        for st, n in (("unavailable", 2), ("standby", 1), ("unknown", 2), ("RAISE", 2)):
            ha = HA({et.TCL: [st]})
            t, _, _ = tv(ha)
            self.assertEqual(t.handle("tv.power_on", {"targets": T}), "The TV did not wake.", st)
            self.assertEqual(len(ha.wols), n, st)

    def test_service_failure_still_verifies(self):
        ha = HA({et.TCL: ["off"]}, on_after_wol={et.TCL: 1}, service_fail=True)
        t, logs, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertTrue(any("turn_on failed" in m for m in logs))

    def test_both_tvs(self):
        ha = HA({et.TCL: ["off", "on"], et.ONN: ["off"]}, on_after_wol={et.ONN: 2})
        t, logs, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": B}), "Okay.")
        self.assertEqual(ha.wols, ["02:00:00:00:00:20"])  # only the one still asleep
        self.assertEqual([c[2]["entity_id"] for c in ha.calls], [et.TCL, et.ONN])  # both woken before polling

    def test_both_one_fails(self):
        ha = HA({et.TCL: ["on"], et.ONN: ["off"]})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": B}), "Okay. The Google TV box did not wake.")
        ha = HA({et.TCL: ["off"], et.ONN: ["unavailable"]})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": B}), "The TV and the Google TV box did not wake.")
        self.assertEqual(ha.wols, ["02:00:00:00:00:20", "02:00:00:00:00:10", "02:00:00:00:00:20"])  # onn at t=0, both at 15 s

    def test_onn_only(self):
        ha = HA({et.ONN: ["off"]})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.power_on", {"targets": O}), "The Google TV box did not wake.")
        self.assertEqual(ha.wols, ["02:00:00:00:00:20"])

    def test_youtube_tcl_relaunch_after_wol(self):
        ha = HA({et.TCL: ["off"]}, on_after_wol={et.TCL: 1})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.youtube", {"targets": T}), "Okay.")
        yt = {"entity_id": et.TCL, "activity": et.YT_URL}
        self.assertEqual(ha.calls, [("remote", "turn_on", yt), ("remote", "turn_on", yt)])

    def test_youtube_tcl_first_try_single_call(self):
        ha = HA({})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.youtube", {"targets": T}), "Okay.")
        self.assertEqual(len(ha.calls), 1)

    def test_youtube_onn_not_woke_skips_keys(self):
        ha = HA({et.ONN: ["off"]})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.youtube", {"targets": O}), "The Google TV box did not wake.")
        self.assertFalse([c for c in ha.calls if c[1] == "send_command"])

    def test_youtube_onn_woke_sends_keys(self):
        ha = HA({})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.youtube", {"targets": O}), "Okay.")
        self.assertEqual(len([c for c in ha.calls if c[1] == "send_command"]), 7)

    def test_off_flag_restores_old(self):
        ha = HA({et.TCL: ["off"]})
        t, _, sleeps = tv(ha, verify=False)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual((ha.wols, sleeps, ha.reads), ([], [], {}))
        for v, exp in (("off", False), ("OFF", False), ("0", False), ("no", False), ("on", True), ("", True)):
            os.environ["ECHO_TV_VERIFY"] = v
            try:
                self.assertEqual(et.verify_enabled(), exp, v)
            finally:
                del os.environ["ECHO_TV_VERIFY"]
        self.assertTrue(et.verify_enabled())  # default on

    def test_default_constructor_is_old_path(self):  # phone-remote pr_tv builds TV(ha, log=...) and keeps old behaviour
        ha = HA({et.TCL: ["off"]})
        self.assertEqual(et.TV(ha, sleep=lambda s: None).handle("tv.power_on", {"targets": T}), "Okay.")
        self.assertEqual(ha.reads, {})

    def test_guard_unaffected(self):
        for key in ("VOLUME_UP", "MUTE", "MEDIA_PLAY_PAUSE", "VOLUME_DOWN"):
            ha = HA({et.TCL: ["off"], et.ONN: ["unavailable"]})
            t, _, _ = tv(ha)
            self.assertEqual(t.handle("tv.key", {"targets": B, "key": key}), "The TV and the Google TV box are off.")
            self.assertEqual((ha.calls, ha.wols), ([], []))
        ha = HA({et.ONN: ["off"]})
        t, _, _ = tv(ha)
        self.assertEqual(t.handle("tv.key", {"targets": O, "key": "HOME"}), "Okay.")  # HOME still wakes, no verify/WoL
        self.assertEqual((len(ha.calls), ha.wols), (1, []))
        ha = HA({et.TCL: ["on"]})
        t, _, _ = tv(ha)
        t.handle("tv.power_off", {"targets": T})
        self.assertEqual((ha.calls, ha.wols), ([("remote", "turn_off", {"entity_id": et.TCL})], []))


class FakeSock:
    sent = []

    def __init__(self, fam, typ):
        self.fam, self.typ, self.opts, self.closed = fam, typ, [], False

    def setsockopt(self, *a):
        self.opts.append(a)

    def sendto(self, data, addr):
        FakeSock.sent.append((self, data, addr))

    def close(self):
        self.closed = True


class Wol(unittest.TestCase):
    def test_packet(self):
        p = et.magic_packet("02:00:00:00:00:10")
        self.assertEqual(len(p), 102)
        self.assertEqual(p[:6], b"\xff" * 6)
        self.assertEqual(p[6:12], bytes.fromhex("020000000010"))
        self.assertEqual(p[6:], bytes.fromhex("020000000010") * 16)
        with self.assertRaises(ValueError):
            et.magic_packet("02:00:00")

    def test_send_uses_broadcast_udp9(self):
        FakeSock.sent = []
        _orig_send_wol("02:00:00:00:00:20", sock_factory=FakeSock)
        (s, data, addr), = FakeSock.sent
        self.assertEqual(addr, ("192.0.2.255", 9))
        self.assertEqual((s.fam, s.typ), (socket.AF_INET, socket.SOCK_DGRAM))
        self.assertIn((socket.SOL_SOCKET, socket.SO_BROADCAST, 1), s.opts)
        self.assertTrue(s.closed)
        self.assertEqual(data[6:12], bytes.fromhex("020000000020"))

    def test_send_all_broadcast_plus_unicast(self):
        FakeSock.sent = []
        et.send_wol = _orig_send_wol
        try:
            et.send_wol_all("02:00:00:00:00:10", sock_factory=FakeSock)
            et.send_wol_all("02:00:00:00:00:20", sock_factory=FakeSock)
        finally:
            et.send_wol = _no_real_wol
        self.assertEqual([a for _, _, a in FakeSock.sent], [("192.0.2.255", 9), ("192.0.2.31", 9),
                                                           ("192.0.2.255", 9), ("192.0.2.32", 9)])
        self.assertTrue(all(len(d) == 102 for _, d, _ in FakeSock.sent))

    def test_default_wol_is_stubbed_in_tests(self):  # TV() default path resolves send_wol late -> stub raises, logged
        ha = HA({et.TCL: ["unavailable"]})
        logs = []
        t = et.TV(ha, log=logs.append, sleep=lambda s: None, verify=True)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "The TV did not wake.")
        self.assertIn("tv verify: wol send failed AssertionError", logs)

    def test_mac_map(self):
        self.assertEqual(et.WOL_MACS, {et.TCL: "02:00:00:00:00:10", et.ONN: "02:00:00:00:00:20"})

    def test_wol_failure_logged_not_raised(self):
        ha = HA({et.TCL: ["off"]})
        logs = []

        def boom(mac):
            raise OSError("no route")
        t = et.TV(ha, log=logs.append, sleep=lambda s: None, wol=boom, verify=True)
        self.assertEqual(t.handle("tv.power_on", {"targets": T}), "The TV did not wake.")
        self.assertIn("tv verify: wol send failed OSError", logs)


if __name__ == "__main__":
    unittest.main()

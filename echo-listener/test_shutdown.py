"""A blocking long poll must not hold the process up at shutdown (SIGTERM took >10 s, systemd SIGKILLed)."""
import asyncio, os, sys, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L


class Shutdown(unittest.TestCase):
    def test_cancel_during_blocking_poll_exits_fast(self):
        def slow_poll(since, wait):
            time.sleep(8)               # a long poll that outlives the stop timeout budget
            return {"seq": 1}

        async def amain():
            lis = L.Listener.__new__(L.Listener)
            t = asyncio.ensure_future(L.Listener.tap_watch(lis, slow_poll))
            await asyncio.sleep(0.3)    # the poll is now blocked in its thread
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        t0 = time.time()
        asyncio.run(amain())
        self.assertLess(time.time() - t0, 2.0)

    def test_art_probe_stuck_on_adb_does_not_hold_shutdown(self):   # 2026-11-25 stabilize
        import art_idle

        def stuck_probe():
            time.sleep(8)               # adb on a dead Echo: 6 s per serial
            return "home"

        async def amain():
            lis = L.Listener.__new__(L.Listener)
            art = art_idle.ArtIdle(show=None, home=None, busy=lambda: None, music=stuck_probe, page=stuck_probe,
                                   idle_min=0.001, blocking=L.in_daemon_thread, period=0.01)
            art.last -= 10
            t = asyncio.ensure_future(art.run())
            await asyncio.sleep(0.3)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        t0 = time.time()
        asyncio.run(amain())
        self.assertLess(time.time() - t0, 2.0)

    def test_listener_wires_art_probes_to_daemon_threads(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "echo_listener.py")).read()
        self.assertIn("blocking=in_daemon_thread", src)
        self.assertIn("await in_daemon_thread(spotify_echo.watch_tick)", src)
        self.assertIn("echo_actions.warmer(self, log).run(in_daemon_thread)", src)      # reading the instructions can take 30 s
        self.assertIn("in_daemon_thread(echo_actions.warmer(self, log).wake)", src)

    def test_result_and_exception_pass_through(self):
        async def go():
            self.assertEqual(await L.in_daemon_thread(lambda a, b: a + b, 2, 3), 5)
            with self.assertRaises(ValueError):
                await L.in_daemon_thread(lambda: (_ for _ in ()).throw(ValueError("x")))
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()

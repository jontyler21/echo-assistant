#!/usr/bin/env python3
"""The scripts inside the Echo's Claude page and the phone remote, run in Node on stand-ins for the browser (page_scripts.js).
Run: python3 -E -s test_page_scripts.py"""
import json
import os
import shutil
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class PageScripts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run = subprocess.run(["node", os.path.join(HERE, "page_scripts.js"), os.path.join(ROOT, "web", "claude-dashboard.html"),
                              os.path.join(ROOT, "phone-remote", "index.html")], capture_output=True, text=True, timeout=60)
        if run.returncode:
            raise AssertionError(run.stderr)
        cls.seen = json.loads(run.stdout)

    def test_ended_sessions_leave_the_list(self):
        page = self.seen["dashboard"]
        self.assertTrue(page["listed"])
        self.assertFalse(page["stillListed"])
        self.assertEqual(page["note"], "No active sessions")

    def test_a_question_that_times_out_can_be_asked_again(self):
        page = self.seen["dashboard"]
        self.assertTrue(page["sendDisabledWhileWaiting"])
        self.assertFalse(page["sendDisabledAfterTimeout"])
        self.assertIn("took too long", page["answerAfterTimeout"])

    def test_an_old_recording_limit_does_not_cut_off_the_next_one(self):
        self.assertEqual(self.seen["dashboard"]["recordings"], 2)
        self.assertEqual(self.seen["dashboard"]["limitsLeft"], 1)

    def test_intercom_records_while_held(self):
        self.assertEqual(self.seen["held"], {"recording": True, "state": "rec", "tracksStopped": 0, "closed": 0})

    def test_intercom_never_records_after_letting_go(self):
        self.assertEqual(self.seen["letGoEarly"], {"recording": False, "state": "idle", "tracksStopped": 1, "closed": 1})

    def test_text_typed_while_waiting_stays(self):
        self.assertEqual(self.seen["boxAfterSending"], "")
        self.assertEqual(self.seen["boxAfterTypingMore"], "second")


if __name__ == "__main__":
    unittest.main()

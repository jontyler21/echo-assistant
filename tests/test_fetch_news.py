#!/usr/bin/env python3
"""fetch_news.py stays inside Home Assistant's 60 s limit when the news sites do not answer. No network.
Run: python3 -E -s test_fetch_news.py"""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("fetch_news", os.path.join(os.path.dirname(HERE), "ha-scripts", "fetch_news.py"))
N = importlib.util.module_from_spec(spec)
spec.loader.exec_module(N)
HA_LIMIT = 60


class Budget(unittest.TestCase):
    def test_sites_that_do_not_answer(self):
        now, tried = [1_800_000_000.0], []

        def urlopen(req, timeout):
            tried.append(req.full_url)
            now[0] += timeout                 # the whole timeout passes, every time
            raise TimeoutError("timed out")

        with tempfile.TemporaryDirectory() as d:
            old = {"title": "Kept", "link": "https://x.invalid/1", "ts": 1_799_999_000, "tag": "NBC", "source": "NBC News", "desc": "Text."}
            with open(os.path.join(d, "news_cache.json"), "w") as f:
                json.dump({"articles": {}, "hosts": {}, "feeds": {N.FEEDS[-1]["url"]: {"items": [old]}}}, f)
            started = now[0]
            with mock.patch.object(N.time, "time", lambda: now[0]), mock.patch.object(N.urllib.request, "urlopen", urlopen), \
                    mock.patch.object(N.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)), \
                    mock.patch.object(N.sys, "argv", ["fetch_news.py", "--out-dir", d]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                N.main()
            self.assertLess(now[0] - started, HA_LIMIT)
            self.assertTrue(tried)
            with open(os.path.join(d, "news.json")) as f:
                self.assertEqual([i["title"] for i in json.load(f)["items"]], ["Kept"])      # a feed that was not reached keeps its stories


if __name__ == "__main__":
    unittest.main()

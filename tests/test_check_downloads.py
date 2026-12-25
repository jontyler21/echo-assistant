#!/usr/bin/env python3
"""Tests for the parts of check_downloads.py that decide; the servers themselves are asked by the weekly run."""
import hashlib, json, sys, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import check_downloads as C

D = "sha256:" + "a" * 64


class Images(unittest.TestCase):
    def test_every_image_of_the_package_is_pinned(self):
        found = C.pinned_images((ROOT / "setup/templates/compose.yaml").read_text())
        self.assertEqual(len(found), 5)
        self.assertEqual({r for r, _n, _d in found}, {"registry-1.docker.io", "ghcr.io"})

    def test_names_become_registry_addresses(self):
        self.assertEqual(C.pinned_images(f"  image: nginx@{D}\n  image: a/b@{D}\n  image: ghcr.io/c/d@{D}\n"),
                         [("registry-1.docker.io", "library/nginx", D), ("registry-1.docker.io", "a/b", D), ("ghcr.io", "c/d", D)])

    def test_an_image_without_a_digest_is_refused(self):
        with self.assertRaisesRegex(ValueError, "nginx:latest is not pinned"):
            C.pinned_images("  image: nginx:latest\n")

    def problem(self, manifest, config=None, digest=None):
        raw = json.dumps(manifest).encode()
        return C.image_problem(raw, digest or "sha256:" + hashlib.sha256(raw).hexdigest(), lambda d: json.dumps(config))

    def test_the_platform_has_to_be_there(self):
        self.assertIsNone(self.problem({"manifests": [{"platform": {"architecture": "arm64", "os": "linux"}}, {"platform": {"architecture": "amd64", "os": "linux"}}]}))
        self.assertIn("x86_64", self.problem({"manifests": [{"platform": {"architecture": "arm64", "os": "linux"}}]}))
        self.assertIsNone(self.problem({"config": {"digest": D}}, {"architecture": "amd64"}))
        self.assertIn("x86_64", self.problem({"config": {"digest": D}}, {"architecture": "arm64"}))

    def test_another_manifest_than_the_pinned_one_is_noticed(self):
        self.assertIn("something else", self.problem({"manifests": []}, digest=D))


class LocalModels(unittest.TestCase):
    def test_a_model_that_was_replaced_is_noticed(self):
        right = {m.source: (m.sha256, m.size) for m in C.local_model.MODELS}
        with mock.patch.object(C.downloads, "fetch"), mock.patch.object(C, "published", right.get):
            self.assertEqual([p for _n, p in C.local()], [None] * (1 + len(right)))
        with mock.patch.object(C.downloads, "fetch"), mock.patch.object(C, "published", return_value=("0" * 64, 1)):
            self.assertEqual([p is None for _n, p in C.local()], [True] + [False] * len(right))


class Result(unittest.TestCase):
    def test_one_missing_file_makes_the_run_fail(self):
        with mock.patch.object(C, "web", lambda: iter([("a", None), ("b", "gone")])), mock.patch("builtins.print") as said:
            self.assertEqual(C.main(["web"]), 1)
        self.assertIn("gone", str(said.call_args_list))
        with mock.patch.object(C, "web", lambda: iter([("a", None)])), mock.patch("builtins.print"):
            self.assertEqual(C.main(["web"]), 0)


if __name__ == "__main__":
    unittest.main()

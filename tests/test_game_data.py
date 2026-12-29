"""Tests of patcher/device.py's game data copy and EVR-Runtime switches, on a made-up headset.

    python -m unittest discover tests
"""
import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "patcher"))
import device  # noqa: E402
import evr  # noqa: E402

BASE = "_data/5932408047/rad15/android/"
FILES = {BASE + d + n: (d + n).encode() * 50 for d in ("manifests/", "packages/") for n in ("a", "b")}


class Headset:
    """device.Storage, with its files in a dict."""
    base, frame, fail_on = "/base", None, None

    def __init__(self, files=None):
        self.files, self.puts = dict(files or {}), []

    def __call__(self, adb, serial):
        return self

    def sh(self, cmd):
        name = re.match(r"cat '/base/([^']+)'", cmd)[1]
        return 0, self.files.get(name, b"").decode()

    def check_writable(self):
        pass

    def done(self):
        pass

    def has_game_data(self):
        return all(sum(f.startswith("files/" + BASE + d) for f in self.files) >= 2 for d in ("manifests", "packages"))

    def sizes(self, rel):
        return {n: len(d) for n, d in self.files.items() if n.startswith(rel)}

    def sha256(self, rel):
        return hashlib.sha256(self.files.get(rel, b"")).hexdigest()

    def put(self, local, rel, progress=None):
        if rel == self.fail_on:
            raise IOError("unplugged")
        with open(local, "rb") as f:
            self.files[rel] = f.read()
        self.puts.append(rel)


class GameData(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.zip = os.path.join(self.tmp.name, "made.zip")
        with zipfile.ZipFile(self.zip, "w") as z:
            for n, d in FILES.items():
                z.writestr(n, d)
        self.sha = evr.sha256_file(self.zip)
        self.marker = {device.DATA_MARKER: f"complete {self.sha}".encode()}
        self.all = {"files/" + n: d for n, d in FILES.items()}

    def install(self, headset):
        def download(cache, sha, log, say):
            self.assertEqual(sha, self.sha)
            path = os.path.join(self.tmp.name, "copy.zip")
            with open(self.zip, "rb") as a, open(path, "wb") as b:
                b.write(a.read())
            self.downloads += 1
            return path
        self.downloads = 0
        with mock.patch.object(device, "Storage", headset), mock.patch.object(device, "DATA", self.tmp.name), \
                mock.patch.object(evr, "cdn_sha256", lambda p: self.sha), \
                mock.patch.object(evr, "download_game_data", download):
            device.install_game_data("adb", "serial", log=lambda m: None)

    def test_empty_headset(self):
        h = Headset()
        self.install(h)
        self.assertEqual(h.files, {**self.all, **self.marker})
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "copy.zip")))

    def test_there_already(self):
        h = Headset({**self.all, **self.marker})
        self.install(h)
        self.assertEqual((self.downloads, h.puts), (0, []))

    def test_only_what_differs_is_copied(self):
        name = "files/" + BASE + "packages/b"
        h = Headset({**self.all, name: b"x" * len(self.all[name]), "config.json": b"login"})
        self.install(h)
        self.assertEqual([p for p in h.puts if p != device.DATA_MARKER], [name])
        self.assertEqual(h.files, {**self.all, **self.marker, "config.json": b"login"})

    def test_cut_off_isnt_finished(self):
        h = Headset({**self.all, device.DATA_MARKER: b"complete " + b"0" * 64, "files/" + BASE + "packages/b": b""})
        h.fail_on = "files/" + BASE + "packages/b"
        with self.assertRaises(IOError):
            self.install(h)
        self.assertEqual(h.files[device.DATA_MARKER], b"unpacking")


class Switches(unittest.TestCase):
    CONFIG, OFF = "files/EVR/config.json", "files/EVR/evr-off-updates"

    def prepare(self, files=None, frame=False, pico=False):
        h = Headset(files)
        h.frame = frame
        with mock.patch.object(device, "Storage", h):
            device.prepare_evr("adb", "serial", pico, log=lambda m: None)
        return h.files

    def test_quest_has_none(self):
        self.assertEqual(self.prepare(), {})

    def test_frame_and_pico(self):
        off = {"combat": False, "maps": False}
        got = self.prepare(frame=True)
        self.assertEqual(json.loads(got[self.CONFIG]), off)
        self.assertIn(self.OFF, got)
        got = self.prepare(pico=True)
        self.assertEqual(json.loads(got[self.CONFIG]), off)
        self.assertNotIn(self.OFF, got)

    def test_the_players_own_settings_stay(self):
        got = self.prepare({self.CONFIG: b'{"combat": true, "cdn_kbps": 5}'}, frame=True)
        self.assertEqual(json.loads(got[self.CONFIG]), {"combat": True, "maps": False, "cdn_kbps": 5})
        for body in (b"{broken", b"[]"):
            self.assertEqual(self.prepare({self.CONFIG: body}, pico=True), {self.CONFIG: body})


if __name__ == "__main__":
    unittest.main()

"""Tests of patcher/evr.py (downloading, checking, the kit) and of what patch.py makes of its APK.

    python -m unittest discover tests

Everything is made up here; nothing is downloaded.
"""
import base64
import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "patcher"))
import evr  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat  # noqa: E402

evr.RETRY_DELAY = 0.001
DATA = bytes(range(256)) * 20000   # 5 MB: more than one read
SHA = hashlib.sha256(DATA).hexdigest()


def sha(b):
    return hashlib.sha256(b).hexdigest()


class Server(http.server.BaseHTTPRequestHandler):
    log, plan = [], []   # plan: what the next answers do instead of the usual

    def log_message(self, *a):
        pass

    def do_GET(self):
        rng = self.headers.get("Range")
        self.log.append(rng)
        what = self.plan.pop(0) if self.plan else None
        if isinstance(what, int):
            self.send_response(what)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start = int(rng[6:-1]) if rng and what != "no-range" else 0
        if start >= len(DATA):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(DATA)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if start else 200)
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(DATA) - 1}/{len(DATA)}")
        self.send_header("Content-Length", str(len(DATA) - start))
        self.end_headers()
        body = DATA[start:]
        if what == "damage":
            body = b"\xff" + body[1:]
        self.wfile.write(body[:2_500_000] if what == "cut" else body)
        self.close_connection = True


class Download(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/f"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "f")
        Server.log.clear()
        Server.plan.clear()

    def get(self, *plan):
        Server.plan[:] = plan
        evr.download(self.url, self.path, SHA)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), DATA)
        self.assertFalse(os.path.exists(self.path + ".part"))

    def part(self, data):
        with open(self.path + ".part", "wb") as f:
            f.write(data)

    def test_whole_then_used_again(self):
        self.get()
        self.get()
        self.assertEqual(Server.log, [None])

    def test_damaged_file_there_is_replaced(self):
        with open(self.path, "wb") as f:
            f.write(b"old")
        self.get()

    def test_cut_off_goes_on(self):
        self.get("cut")
        self.assertEqual(len(Server.log), 2)
        self.assertNotEqual(Server.log[1], None)

    def test_busy_server(self):
        self.get(503, 429, 500)

    def test_gives_up_but_keeps_the_part(self):
        self.part(DATA[:1000])
        with self.assertRaisesRegex(evr.EvrError, "connection was lost"):
            self.get(503, 503, 503, 503)
        self.assertEqual(os.path.getsize(self.path + ".part"), 1000)

    def test_missing_isnt_tried_again(self):
        with self.assertRaisesRegex(evr.EvrError, "isn't on the download server"):
            self.get(404)
        self.assertEqual(len(Server.log), 1)

    def test_server_without_ranges(self):
        self.part(DATA[:1000])
        self.get("no-range")

    def test_part_is_all_there(self):
        self.part(DATA)
        self.get()

    def test_part_too_long(self):
        self.part(DATA + b"x")
        self.get()

    def test_part_of_another_version_gets_one_clean_start(self):
        self.part(b"\0" * 1000)
        self.get()
        self.assertEqual(Server.log, ["bytes=1000-", None])

    def test_damaged(self):
        with self.assertRaisesRegex(evr.EvrError, "damaged"):
            self.get("damage")
        self.assertEqual(os.listdir(self.tmp.name), [])


class Lists(unittest.TestCase):
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()

    def signed(self, label="RELEASE", tamper=False, **change):
        m = {"schema": 1, "version": "1.0.7", "channel": "stable", "expires": 1,
             "kit": {"url": "https://x/kit.zip", "sha256": SHA}, **change}
        body = json.dumps(m)
        sig = base64.b64encode(self.key.sign(body.encode())).decode()
        return json.dumps({"manifest": body.replace("kit.zip", "bad.zip") if tamper else body,
                           "sigs": [{"key": "DEV", "sig": "AAAA"}, {"key": label, "sig": sig}]})

    def refused(self, why, body, beta=False, key=None):
        with self.assertRaisesRegex(evr.EvrError, why):
            evr.open_release(body, beta, key or self.public)

    def test_release(self):
        self.assertEqual(evr.open_release(self.signed(), False, self.public), ("1.0.7", "https://x/kit.zip", SHA))
        self.assertEqual(evr.open_release(self.signed(channel="beta"), True, self.public)[0], "1.0.7")

    def test_not_signed(self):
        self.refused("isn't signed", self.signed(tamper=True))
        self.refused("isn't signed", self.signed(label="DEV"))
        self.refused("isn't signed", self.signed(), key=evr.RELEASE_KEY)
        self.refused("isn't signed", json.dumps({"manifest": "{}", "sigs": []}))
        self.refused("isn't signed", json.dumps({"manifest": "{}", "sigs": [{"key": "RELEASE", "sig": "%%"}, 5]}))

    def test_signed_but_not_for_this(self):
        self.refused("another channel", self.signed(), beta=True)
        self.refused("another channel", self.signed(channel="beta"))
        self.refused("too old", self.signed(version="1.0.4"))
        self.refused("too old", self.signed(kit=None))
        self.refused("newer EchoFrame", self.signed(schema=2))
        self.refused("couldn't be read", self.signed(version="1.0"))
        self.refused("couldn't be read", self.signed(kit={"url": "http://x/kit.zip", "sha256": SHA}))
        self.refused("couldn't be read", self.signed(kit={"url": "https://x", "sha256": "5"}))
        self.refused("couldn't be read", "<html>")

    def test_cdn_manifest(self):
        files = {"a": {"sha256": SHA.upper()}, "b": {"sha256": "x"}, "c": 5, "d": {}}
        self.assertEqual(evr.parse_cdn_manifest(json.dumps({"version": 1, "files": files})), {"a": SHA})
        for bad in ("", "[]", "{}", '{"version": 2, "files": {}}'):
            with self.assertRaises(evr.EvrError):
                evr.parse_cdn_manifest(bad)


class Kit(unittest.TestCase):
    old, lib = b"0123456789" * 10, b"new library"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def kit(self, files=None, **change):
        new = self.old[:5] + b"AB" + self.old[7:]
        j = {"format": 1, "version": "1.0.7", "package": evr.PACKAGE,
             "add": [{"path": "lib/add.so", "from": "k/add.so", "sha256": sha(self.lib)}],
             "replace": [{"path": "lib/rep.so", "from": "k/add.so", "sha256": sha(self.lib)}],
             "bytes": [{"path": "lib/libr15.so", "size": len(self.old), "sha256_before": [sha(self.old)],
                        "sha256_after": sha(new), "runs": [{"offset": 5, "old": b"56".hex(), "new": b"AB".hex()}]}], **change}
        path = os.path.join(self.tmp.name, "kit.zip")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("patch.json", json.dumps(j))
            for n, d in (files or {"k/add.so": self.lib}).items():
                z.writestr(n, d)
        return path

    def test_refused(self):
        run = {"path": "lib/x", "size": 4, "sha256_before": [SHA], "sha256_after": SHA}
        for why, change in (
                ("newer EchoFrame", {"format": 2}), ("it is for", {"package": "x"}),
                ("may not change", {"add": [{"path": "AndroidManifest.xml", "from": "k/add.so", "sha256": sha(self.lib)}]}),
                ("may not change", {"add": [{"path": "../x", "from": "k/add.so", "sha256": sha(self.lib)}]}),
                ("wrong checksum", {"add": [{"path": "x", "from": "k/add.so", "sha256": SHA}]}),
                ("damaged", {"add": [{"path": "x", "from": "k/none", "sha256": SHA}]}),
                ("listed twice", {"add": [{"path": "lib/rep.so", "from": "k/add.so", "sha256": sha(self.lib)}]}),
                ("bad byte run", {"bytes": [{**run, "runs": [{"offset": 3, "old": "0000", "new": "0000"}]}]}),
                ("bad byte run", {"bytes": [{**run, "runs": [{"offset": 0, "old": "00", "new": "0000"}]}]}),
                ("bad name", {"manifest": {"add_permissions": ["a b"]}})):
            with self.subTest(why, change=change), self.assertRaisesRegex(evr.EvrError, why):
                evr.Kit(self.kit(**change))
        with self.assertRaisesRegex(evr.EvrError, "unsafe"):
            evr.Kit(self.kit({"k/add.so": self.lib, "../evil": b""}))

    def test_doesnt_fit_leaves_nothing(self):
        kit = evr.Kit(self.kit())
        apk, out = os.path.join(self.tmp.name, "a.apk"), os.path.join(self.tmp.name, "out.apk")
        good = {"AndroidManifest.xml": b"", "lib/rep.so": b"", "lib/libr15.so": self.old}
        for why, files in (("already in it", {**good, "lib/add.so": b""}), ("is missing", {"lib/rep.so": b""}),
                           ("another size", {**good, "lib/libr15.so": b"x"}),
                           ("another version", {**good, "lib/libr15.so": self.old[::-1]}),
                           ("manifest", good)):
            with zipfile.ZipFile(apk, "w") as z:
                for n, d in files.items():
                    z.writestr(n, d)
            with self.subTest(why), self.assertRaises(Exception) as e:
                evr.apply_kit(apk, kit, out)
            self.assertFalse(os.path.exists(out) or os.path.exists(out + ".part"), e.exception)


if __name__ == "__main__":
    unittest.main()

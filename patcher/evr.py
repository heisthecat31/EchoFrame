"""Where Echo VR comes from, and how it is checked: the same as the Echo VR installer app
(github.com/heisthecat31/EchoVR-Installer, app/src/main/java/com/echovr/installer/core).

  the CDN list      cdn-manifest's manifest.json: the sha256 of every file on the CDN
  the original APK  quest/base/echostore.apk on the CDN, checked against that list
  the game data     quest/base/_data.zip on the CDN, checked against that list
  the kit           evr-runtime-quest.zip of the current EVR-Runtime release: its address and sha256
                    come from the release's manifest.signed.json, which has to carry EVR-Runtime's own
                    Ed25519 signature

The kit's patch.json says what it does to the original APK: libraries to add and replace (sha256
each), byte runs inside the game's own libraries (sha256 before and after) and manifest entries.
apply_kit() does that and checks all of it; on any mismatch there is no output file.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.request
import zipfile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import axml

CDN = "https://cdn.readyatdusk.com/"
CDN_MANIFEST = "https://raw.githubusercontent.com/echo-vrce/cdn-manifest/main/manifest.json"
STORE_APK = "quest/base/echostore.apk"
DATA_ZIP = "quest/base/_data.zip"
RELEASES = "https://github.com/echo-vrce/EVR-Runtime/releases/"
# The public half of the key EVR-Runtime's releases are signed with (its keys/pinned.txt, RELEASE)
RELEASE_KEY = "4puRi1axlsVTd834wFr4wZfdTaxqijn4Yhyf6iA8QqM="
OLDEST = (1, 0, 5)   # older releases are refused, so nobody can hand out one with a known fault
PACKAGE = "com.readyatdawn.r15"
UA = {"User-Agent": "EchoVR-Installer", "Accept-Encoding": "identity"}   # identity: or sizes and ranges mean something else
MAX_FAILURES = 4     # in a row, without a single new byte
RETRY_DELAY = 1.0    # seconds, doubled each time
SHA256 = re.compile(r"[0-9a-f]{64}")
MB = 1_000_000


class EvrError(IOError):
    """Something to tell the player as it is. Trying again right away doesn't change it."""


def is_sha256(s):
    return isinstance(s, str) and SHA256.fullmatch(s) is not None


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# downloading (the installer's Downloader.java)
# ---------------------------------------------------------------------------
def _open(url, headers=None):
    """The response, also a 416. EvrError for an answer that trying again won't change; busy or
    broken for the moment (5xx, 429, 408) is an ordinary IOError: worth another try."""
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers={**UA, **(headers or {})}), timeout=30)
    except urllib.error.HTTPError as e:
        if e.code == 416:
            return e
        e.close()
        if e.code >= 500 or e.code in (408, 429):
            raise IOError(f"HTTP {e.code}")
        if e.code in (404, 410):
            raise EvrError("that file isn't on the download server at the moment. Try again later")
        raise EvrError(f"the download server answered with an error (HTTP {e.code}). Try again later")


def text(url, max_bytes):
    """A small text file."""
    for failures in range(1, MAX_FAILURES + 1):
        try:
            with _open(url, {"Cache-Control": "no-cache"}) as r:
                data = r.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise EvrError("the download server sent something unexpected. Try again later")
            return data.decode("utf-8")
        except EvrError:
            raise
        except UnicodeDecodeError:
            raise EvrError("the download server sent something unexpected. Try again later")
        except Exception as e:   # OSError, http.client's IncompleteRead, ...
            if failures == MAX_FAILURES:
                raise EvrError(f"the download server can't be reached ({e}). Check the internet connection, then try again")
            time.sleep(RETRY_DELAY * 2 ** (failures - 1))


def _content_range(r):
    """(first byte or None, total) of a Content-Range: bytes 100-999/1000, or bytes */1000."""
    m = re.fullmatch(r"bytes (?:(\d+)-\d+|\*)/(\d+)", (r.headers.get("Content-Range") or "").strip())
    return (int(m[1]) if m[1] else None, int(m[2])) if m else (None, 0)


def _fetch_once(url, part, progress):
    """False when the part on disk doesn't fit the server's file and the download has to start over."""
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    with _open(url, {"Range": f"bytes={have}-"} if have else None) as r:
        first, total = _content_range(r)
        if r.status == 416:
            if have and total == have:
                return True   # all there
            os.remove(part)
            return False
        if r.status == 206 and have:
            if first != have:
                os.remove(part)
                return False
        else:   # no resume from this server: from the start
            have, total = 0, int(r.headers.get("Content-Length") or 0)
        done = have
        with open(part, "ab" if have else "wb") as f:
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
                done += len(b)
                if progress:
                    progress(done, total)
        if total and done < total:
            raise IOError("ended early")
    return True


def _fetch(url, part, progress):
    failures = 0
    while True:
        before = os.path.getsize(part) if os.path.isfile(part) else 0
        try:
            if _fetch_once(url, part, progress):
                return
        except EvrError:
            raise
        except Exception as e:
            if os.path.isfile(part) and os.path.getsize(part) > before:
                failures = 0
            failures += 1
            if failures >= MAX_FAILURES:
                raise EvrError(f"the connection was lost ({e}). Try again to continue where it stopped")
            time.sleep(RETRY_DELAY * 2 ** (failures - 1))


def download(url, path, sha256, progress=None):
    """Downloads url to path, going on where an earlier try stopped (<path>.part). Only a file whose
    sha256 is right ever gets its real name; one already there is checked and used again."""
    if os.path.isfile(path):
        if sha256_file(path) == sha256:
            return
        os.remove(path)
    part = path + ".part"
    first = True
    while True:
        resumed = os.path.isfile(part) and os.path.getsize(part) > 0
        _fetch(url, part, progress)
        if sha256_file(part) == sha256:
            break
        os.remove(part)
        # The rest may have been added to bytes of another version: that deserves one clean start
        if not resumed or not first:
            raise EvrError("the download was damaged on the way. Try again")
        first = False
    os.replace(part, path)


def _on_disk(path):
    for p in (path, path + ".part"):
        if os.path.isfile(p):
            return os.path.getsize(p)
    return 0


def size(url):
    """How big a file on the server is; 0 when it doesn't say."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA, method="HEAD"), timeout=30) as r:
            return int(r.headers.get("Content-Length") or 0)
    except (OSError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# the lists (CdnManifest.java, ReleaseManifest.java)
# ---------------------------------------------------------------------------
def parse_cdn_manifest(body):
    """{path: sha256}. A bad entry counts as missing."""
    try:
        root = json.loads(body)
        if root["version"] != 1:
            raise EvrError("the download list has a newer format. Get the newest EchoFrame, then try again")
        return {p: e["sha256"].lower() for p, e in root["files"].items()
                if isinstance(e, dict) and isinstance(e.get("sha256"), str) and is_sha256(e["sha256"].lower())}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise EvrError("the download list couldn't be read. Try again in a few minutes")


def cdn_sha256(path):
    """The sha256 the CDN list gives for path. Without one it must not be downloaded."""
    sha = parse_cdn_manifest(text(CDN_MANIFEST, 4 << 20)).get(path)
    if not sha:
        raise EvrError(f"{path.rsplit('/', 1)[-1]} isn't on the download server at the moment. Try again later")
    return sha


def _is_signed(signed, sigs, public_key):
    for s in sigs:
        if not isinstance(s, dict) or s.get("key") != "RELEASE":
            continue
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True)).verify(
                base64.b64decode(s["sig"], validate=True), signed.encode("utf-8"))
            return True
        except (InvalidSignature, ValueError, KeyError, TypeError):
            pass   # not this one
    return False


def open_release(body, beta=False, public_key=RELEASE_KEY):
    """(version, kit url, kit sha256) of a manifest.signed.json: {"manifest": text, "sigs": [{"key",
    "sig"}]}. Nothing in the text is looked at before its signature has been checked. Its "expires"
    is left alone on purpose, as in the installer: installs go on when there was no release for long."""
    unreadable = EvrError("the EVR-Runtime release's signature file couldn't be read. Try again later")
    try:
        envelope = json.loads(body)
        signed, sigs = envelope["manifest"], envelope["sigs"]
        if not isinstance(signed, str) or not isinstance(sigs, list):
            raise unreadable
    except (ValueError, KeyError, TypeError):
        raise unreadable
    if not _is_signed(signed, sigs, public_key):
        raise EvrError("this Echo VR release isn't signed by EVR-Runtime, so it isn't safe to use")
    try:
        m = json.loads(signed)
        if m["schema"] != 1:
            raise EvrError("this Echo VR release needs a newer EchoFrame. Get the newest one, then try again")
        channel = "beta" if beta else "stable"
        if m["channel"] != channel:
            raise EvrError(f"the download server sent a release of another channel, not {channel}")
        version, kit = m["version"], m.get("kit")
        if not re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", version):
            raise unreadable
        if not kit or tuple(map(int, version.split("."))) < OLDEST:
            raise EvrError(f"the Echo VR release on the server ({version}) is too old for this EchoFrame. Try again later")
        if not is_sha256(kit["sha256"]) or not kit["url"].startswith("https://"):
            raise unreadable
        return version, kit["url"], kit["sha256"]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise unreadable


def latest_release(beta=False):
    """Stable is the release marked latest; beta is the rolling devtest one."""
    return open_release(text(RELEASES + ("download/devtest/" if beta else "latest/download/") + "manifest.signed.json",
                             1 << 20), beta)


# ---------------------------------------------------------------------------
# the kit (PatchKit.java, ApkPatcher.java)
# ---------------------------------------------------------------------------
def _bad(why):
    return EvrError(f"the EVR-Runtime release can't be used: {why}")


def _mismatch(why):
    return EvrError(f"this EVR-Runtime release doesn't fit the original game: {why}")


def _is_safe(path):
    return (isinstance(path, str) and path != "" and not re.search(r"[\\:\0]", path)
            and all(p not in ("", ".", "..") for p in path.split("/")))


def is_signature_file(name):
    if not name.startswith("META-INF/") or "/" in name[9:]:
        return False
    f = name[9:].upper()
    return f == "MANIFEST.MF" or f.startswith("SIG-") or f.endswith((".SF", ".RSA", ".DSA", ".EC"))


class Kit:
    """evr-runtime-quest.zip, opened and checked as far as that goes without the game's APK."""

    def __init__(self, path):
        try:
            with zipfile.ZipFile(path) as z:
                if not all(_is_safe(n.rstrip("/")) for n in z.namelist()):
                    raise _bad("unsafe file name in it")
                j = json.loads(z.read("patch.json"))
                if j["format"] != 1:
                    raise EvrError("this Echo VR release needs a newer EchoFrame. Get the newest one, then try again")
                if j["package"] != PACKAGE:
                    raise _bad(f"it is for {j['package']}")
                self.version, seen = j["version"], set()
                self.add = self._files(z, j.get("add"), seen)
                self.replace = self._files(z, j.get("replace"), seen)
                self.bytes = {self._apk_path(b["path"], seen): self._runs(b) for b in j.get("bytes") or []}
                m = j.get("manifest") or {}
                self.permissions = [self._name(p) for p in m.get("add_permissions") or []]
                self.features = []
                for f in m.get("add_features") or []:
                    if isinstance(f, dict) and f.get("required"):
                        raise _bad(f"it needs the feature {f.get('name')}")
                    self.features.append(self._name(f["name"] if isinstance(f, dict) else f))
        except (zipfile.BadZipFile, KeyError, ValueError, TypeError, AttributeError) as e:
            raise _bad(f"it is damaged ({type(e).__name__})")

    @staticmethod
    def _name(name):
        if not re.fullmatch(r"[A-Za-z0-9_.]{1,200}", name):
            raise _bad("bad name in its manifest changes")
        return name

    @staticmethod
    def _apk_path(path, seen):
        """A path inside the APK that the kit may touch, listed once only."""
        if not _is_safe(path) or path.startswith("META-INF/") or path == "AndroidManifest.xml":
            raise _bad(f"it may not change {path}")
        if path in seen:
            raise _bad(f"{path} is listed twice")
        seen.add(path)
        return path

    def _files(self, z, items, seen):
        out = {}
        for i in items or []:
            path = self._apk_path(i["path"], seen)
            data = z.read(i["from"])
            if hashlib.sha256(data).hexdigest() != i["sha256"]:
                raise _bad(f"wrong checksum: {i['from']}")
            out[path] = data
        return out

    @staticmethod
    def _runs(b):
        if not b["sha256_before"] or not all(map(is_sha256, [*b["sha256_before"], b["sha256_after"]])):
            raise _bad(f"bad checksum for {b['path']}")
        runs, end = [], 0
        for off, old, new in sorted((r["offset"], bytes.fromhex(r["old"]), bytes.fromhex(r["new"])) for r in b["runs"]):
            if not old or len(old) != len(new) or off < end or off + len(old) > b["size"]:
                raise _bad(f"bad byte run in {b['path']}")
            runs.append((off, old, new))
            end = off + len(old)
        return b["size"], set(b["sha256_before"]), b["sha256_after"], runs


def _patch_bytes(name, data, patch):
    n, before, after, runs = patch
    if len(data) != n:
        raise _mismatch(f"{name} has another size")
    if hashlib.sha256(data).hexdigest() not in before:
        raise _mismatch(f"{name} is another version")
    data = bytearray(data)
    for off, old, new in runs:
        if data[off:off + len(old)] != old:
            raise _mismatch(f"{name} differs at 0x{off:x}")
        data[off:off + len(old)] = new
    if hashlib.sha256(data).hexdigest() != after:
        raise _mismatch(f"{name} came out wrong")
    return bytes(data)


def apply_kit(original, kit, out):
    """The original APK with the kit in it, unsigned (patch.py signs what it makes from it)."""
    part = out + ".part"
    try:
        with zipfile.ZipFile(original) as zin, zipfile.ZipFile(part, "w") as zout:
            names = set(zin.namelist())
            for p in kit.add:
                if p in names:
                    raise _mismatch(f"{p} is already in it")
            for p in [*kit.replace, *kit.bytes, "AndroidManifest.xml"]:
                if p not in names:
                    raise _mismatch(f"{p} is missing")
            like = None
            for info in zin.infolist():
                n = info.filename
                if is_signature_file(n):
                    continue   # the original's own: it can't match any more
                data = kit.replace[n] if n in kit.replace else zin.read(n)
                if n in kit.bytes:
                    data = _patch_bytes(n, data, kit.bytes[n])
                elif n == "AndroidManifest.xml":
                    try:
                        m = axml.Manifest(data)
                        for p in kit.permissions:
                            m.add_uses_permission(p)
                        for f in kit.features:
                            m.add_uses_feature(f)
                        data = m.to_bytes()
                    except axml.AxmlError as e:
                        raise _mismatch(f"its manifest can't be changed ({e})")
                new = zipfile.ZipInfo(n, info.date_time)
                new.compress_type, new.external_attr = info.compress_type, info.external_attr
                zout.writestr(new, data, compresslevel=1)   # only a step on the way: fast, not small
                if n.endswith("/libr15.so"):
                    like = info
            for p in sorted(kit.add):
                new = zipfile.ZipInfo(p, like.date_time if like else (2026, 1, 1, 0, 0, 0))
                new.compress_type = like.compress_type if like else zipfile.ZIP_DEFLATED
                new.external_attr = like.external_attr if like else 0
                zout.writestr(new, kit.add[p], compresslevel=1)
        os.replace(part, out)
    except zipfile.BadZipFile:
        raise _mismatch("the original APK is damaged")
    finally:
        if os.path.isfile(part):
            os.remove(part)


# ---------------------------------------------------------------------------
# what the patcher calls
# ---------------------------------------------------------------------------
def _delete_others(cache, prefix, keep):
    """Other versions of a download."""
    for f in os.listdir(cache):
        if f.startswith(prefix) and not f.startswith(keep):
            try:
                os.remove(os.path.join(cache, f))
            except OSError:
                pass


def _progress(say, label, start, share):
    return lambda d, t: say(start + (share * d / t if t else 0),
                            f"{label}: {d / MB:.0f}" + (f" of {t / MB:.0f} MB" if t else " MB"))


def download_quest_apk(cache, log=print, say=None, beta=False):
    """The original Echo VR with the current EVR-Runtime release in it, made in the folder cache from
    checked downloads. Returns (path, EVR-Runtime version). say(fraction, text)."""
    say = say or (lambda f, t: None)
    os.makedirs(cache, exist_ok=True)
    say(0, "Finding the newest Echo VR...")
    # Everything small first, so a missing piece is known before a long download
    store_sha = cdn_sha256(STORE_APK)
    version, kit_url, kit_sha = latest_release(beta)
    log(f"EVR-Runtime {version}: signed by EVR-Runtime's release key")
    store_name, kit_name = f"echostore-{store_sha[:16]}.apk", f"evr-runtime-quest-{kit_sha[:16]}.zip"
    store, kit_file = os.path.join(cache, store_name), os.path.join(cache, kit_name)
    _delete_others(cache, "echostore-", store_name)
    _delete_others(cache, "evr-runtime-quest-", kit_name)
    _delete_others(cache, "nevr-runtime-", "\0")   # up to EchoFrame 0.7.1: an APK and game data nothing reads any more
    left = max(0, size(CDN + STORE_APK) - _on_disk(store))
    if shutil.disk_usage(cache).free < left + 300 * MB:   # the kit, and the APK made below
        raise EvrError(f"not enough free space in {cache}: Echo VR needs about {(left + 300 * MB) / MB:.0f} MB")
    download(CDN + STORE_APK, store, store_sha, _progress(say, "Downloading Echo VR", 0, .8))
    log(f"  {STORE_APK}: sha256 {store_sha} (matches the CDN list)")
    download(kit_url, kit_file, kit_sha, _progress(say, f"Downloading EVR-Runtime {version}", .8, .08))
    log(f"  {kit_url}: sha256 {kit_sha} (matches the signed release)")
    say(.9, f"Putting EVR-Runtime {version} into Echo VR...")
    out = os.path.join(cache, f"echovr-evr-{version}{'-beta' if beta else ''}.apk")
    _delete_others(cache, "echovr-evr-", "\0")
    apply_kit(store, Kit(kit_file), out)
    log(f"  EVR-Runtime {version} is in: every changed file matches the release's checksums")
    return out, version


def download_game_data(cache, sha, log=print, say=None):
    """_data.zip in the folder cache, checked against sha (cdn_sha256(DATA_ZIP)). Returns its path."""
    say = say or (lambda f, t: None)
    os.makedirs(cache, exist_ok=True)
    name = f"data-{sha[:16]}.zip"
    path = os.path.join(cache, name)
    _delete_others(cache, "data-", name)
    _delete_others(cache, "_data.zip", "\0")   # up to EchoFrame 0.7.1
    _delete_others(cache, "nevr-runtime-", "\0")
    left = max(0, size(CDN + DATA_ZIP) - _on_disk(path))
    if shutil.disk_usage(cache).free < left + 1200 * MB:   # one file at a time is unpacked beside it
        raise EvrError(f"not enough free space in {cache}: the game data needs about {(left + 1200 * MB) / MB:.0f} MB while copying")
    download(CDN + DATA_ZIP, path, sha, _progress(say, "Downloading game data", 0, 1))
    log(f"  {DATA_ZIP}: sha256 {sha} (matches the CDN list)")
    return path

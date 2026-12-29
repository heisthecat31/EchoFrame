"""EchoQuestXR patcher: turns your Echo VR Quest APK into one that runs on OpenXR.

    python patch.py [<echo.apk>] [-o <out.apk>] [--frame | --pico | --standin-mic]   (or use gui.pyw)

The changes (changes() below; runtime/build.py makes the same ones):
  lib/arm64-v8a/libvrapi.so         replaced by the EchoQuestXR runtime (VrApi on OpenXR)
  lib/arm64-v8a/libopenxr_loader.so added (the Khronos OpenXR loader)
  AndroidManifest.xml               Echo's activity becomes a LAUNCHER entry (Lepton on
                                    Steam Frame needs it) and the OpenXR permissions are
                                    declared (axml.py)
  libr15.so, libassetpatch.so       Steam Frame build only (--frame): the game data path
                                    becomes Echo's private folder (relocate()), and
                                    the Vulkan fixes for its driver (frame_code())
  libovrplatformloader.so           Steam Frame and Pico builds: replaced by EchoQuestXR's
                                    stand-in for Meta's Platform SDK, which isn't on the
                                    Frame (Meta's loader aborts Echo when it finds no
                                    Platform SDK service). In nevr-runtime's APK that file is
                                    the nevr runtime: it stays, and the stand-in replaces
                                    Meta's loader under it (libovrplatformloader_orig.so)
Everything else in the APK is copied unchanged.

With no APK given, Echo VR is downloaded and checked as the Echo VR installer app does it (evr.py):
the original APK plus the current signed EVR-Runtime release. In that APK libvrapi.so is
EVR-Runtime's: it starts EVR-Runtime and passes the calls on to libevr_vrapi.so, so EchoQuestXR's
runtime goes there, and EVR-Runtime's own Platform SDK stand-in stays (evr_changes()).

The result is signed with your own random key (RSA-2048, self-signed), made the first time
and saved next to the APK as <name>.signing-key.pem (keep it private), so no two people share
a signing key. Patching to the same file again reuses that key, so the result updates Echo in
place: Android (and Lepton on Steam Frame) only update an app signed with the same key, and
uninstalling first deletes Echo's app data (on Steam Frame, its game data too).

Signing is JAR (v1) signing in pure Python: Echo targets Android 10 (SDK 29), which
accepts it, and nothing beyond Python and the `cryptography` package is needed.
"""
import argparse
import base64
import datetime
import hashlib
import os
import secrets
import sys
import zipfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import axml  # noqa: E402
import evr  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = "lib/arm64-v8a/"
RUNTIME_FILES = ("libvrapi.so", "libopenxr_loader.so")
# The same runtime under the name EVR-Runtime's libvrapi.so looks for (evr.py's APK)
EVR_VRAPI = "libevr_vrapi.so"
EVR_LOADER = "libevr_loader.so"
EVR_RUNTIME = "libevr_runtime.so"
# Steam Frame build only (runtime/ovrplatform_standin.c): Meta's libovrplatformloader.so needs
# Horizon OS's Platform SDK service; without it, it throws and Echo aborts as it starts its
# OVR provider ("Failed to launch SystemActivities").
FRAME_RUNTIME_FILES = ("libovrplatformloader.so",)
# nevr-runtime's APK (up to EchoFrame 0.7.1 the patcher downloaded it; still works as your own APK): its libovrplatformloader.so is the nevr
# runtime, which needs Meta's loader under this name (DT_NEEDED) and finds ovr_* there. Its
# builds keep the nevr runtime and put the stand-in here instead.
NEVR_PLATFORM_ORIG = "libovrplatformloader_orig.so"
# Meta's VrApi loader 1.1.40 as shipped in Echo VR build 4987566
META_VRAPI_SHA256 = "43bec081aae29781389823f690b5f63932905f76cb96452474a65ef8c16fd3e6"
SIGNATURE_FILES = (".SF", ".RSA", ".DSA", ".EC")
# Where community-patched Echo reads its game data, spelled out in these libraries. On Steam
# Frame, Lepton's /sdcard can't be written from SteamOS and is rebuilt with its Android
# snapshot, so the Frame build reads from Echo's private folder, which Lepton keeps (on the
# Frame: ~/.local/share/Steam/steamapps/compatdata/<instance>/internal/<package>).
MEDIA_DIR = "/sdcard/Android/media/com.readyatdawn.r15"
FRAME_DATA_DIR = "/data/data/com.readyatdawn.r15"
# libovrplatformloader.so: nevr-runtime's shim. libnevr-runtime.so: nevr-runtime 6.18+ moved its runtime
# here, and its data-root hook (CSysInfo::GetDataRootDir) answers the engine with the media root, so
# libr15.so's relocated path is never read unless this library is relocated too.
DATA_DIR_LIBS = ("libr15.so", "libassetpatch.so", "libovrplatformloader.so", "libnevr-runtime.so")
# Code changes in Echo's CGS::Initialize (libr15.so, build 4987566) for the Frame's Mesa
# driver: (what, bytes to find (exactly once), offset in them, replacement).
FRAME_CODE_PATCHES = [
    # VkApplicationInfo engineVersion and apiVersion are set with one `movi v0.2s, #0x1`:
    # apiVersion 1 is version 0.0.1. Quest's driver takes it; Mesa treats it as older than
    # 1.0 and exposes no core functions, so vkCreateInstance fails with
    # VK_ERROR_INCOMPATIBLE_DRIVER. `movi v0.2s, #0x40, lsl #16`: both 0x400000, Vulkan 1.0.
    ("asks for Vulkan 1.0 (was 0.0.1, which Mesa refuses)",
     "2004000f" "283300b9" "e8a32e91" "00001e91", 0, "0044020f"),
    # Echo reads at most 128 device extensions (min(count, 128) into a 128-entry stack array),
    # and an extension VrApi asks for that isn't among them is logged "Required extension %s
    # does not exist" and left out. Mesa lists far more, so VK_ANDROID_external_memory_
    # android_hardware_buffer and VK_EXT_queue_family_foreign (needed by SteamVR) were left
    # out and Echo crashed. The `b` to that log becomes a nop, so VrApi's extensions are
    # always enabled (EchoQuestXR only offers ones the driver has).
    ("enables every Vulkan device extension the runtime asks for (Echo only reads 128)",
     "e80240b9" "9c070091" "d6120491" "9f0308eb" "c3feff54" "d3ffff17" "e8ab4fb9", 20, "1f2003d5"),
    # Echo reserves two queues in the graphics family, one for rendering and one for its
    # uploader (CQueueResolver::Reserve hands out one queue index each). Mesa's turnip has
    # one queue there, so the uploader's reservation fails, its VkQueue stays NULL and its
    # first vkQueueSubmit crashed in libvulkan (crash dump: SIGSEGV at 0, libvulkan.so+0x1d594
    # called from libr15.so+0x18ebb1c). The uploader queue now starts as the render queue
    # (`mov x8, xzr` -> `mov x8, x21`); a successful reservation (Quest) still replaces it.
    ("gives Echo's uploader the render queue when the driver has only one",
     "e8274091" "08010b91" "158560f9" "e8031faa" "7f060031" "b5af05f9" "c0010054", 12, "e80315aa"),
    # Echo's android_main makes its heaps at fixed sizes, from constants that sit together in
    # libr15.so: kSystemMemoryAndroid 400 MiB, then the Gpu (512), Resource (320), GpuResource
    # (128), Texture (50) and Paged (128) heaps. On a Steam Frame the System heap was full about
    # 20 s into a lobby (399 MB used, 2-3 MB available, CElephantAllocator), so every player's
    # cosmetics failed to allocate (1.24 MB each) and weren't drawn; nevr-runtime raises it only in
    # its "combat" builds. The Frame has 16 GB: 800 MiB. (Echo's heaps are reserved, not filled:
    # its resident memory stayed near 1.1 GB, under their 1.6 GB total.)
    # (The runtime can't do this: Echo's Java loads libvrapi.so on its own, before libr15.so.)
    ("gives Echo's System heap 800 MiB (was 400, full in busy lobbies)",
     "0000001900000000" "0000002000000000" "0000001400000000" "0000000800000000" "0000200300000000"
     "0000000800000000", 0, "0000003200000000"),
]
# The same, in Echo's OVR provider (libpnsovr.so). Echo's voice chat reads the microphone once
# per game update (CR15NetVoipBroadcasterCS::UpdateRecord), at most MicAvailable() samples, and
# encodes what it got as one Opus frame (libpnsrad's VoipEncode). MicAvailable always says 960
# (20 ms at 48 kHz): at 72 updates a second that keeps up, but the Frame can run Echo slower,
# and one 20 ms frame an update then can't keep up with the microphone. MicAvailable now says
# 2880, and the Platform SDK stand-in's ovr_Microphone_GetPCM hands over whole Opus frames only
# (20 ms, or 40 ms when Echo has fallen behind; see runtime/ovrplatform_standin.c). Matched with
# MicStop, the function before it, as `mov w0, #960; ret` is also MicCaptureSize.
FRAME_PNSOVR_PATCHES = [
    ("Echo can take a 40 ms Opus frame when it has fallen behind (MicAvailable 960 -> 2880)",
     "282800f0" "001d42f9" "727cfe17" "00788052" "c0035fd6", 12, "00688152"),
]


class PatchError(Exception):
    pass


def find_runtime():
    """The runtime libraries: patcher/runtime/ (release layout) or ../build/ (built from source)."""
    for d in (os.path.join(HERE, "runtime"), os.path.join(HERE, "..", "build")):
        if all(os.path.isfile(os.path.join(d, f)) for f in RUNTIME_FILES + FRAME_RUNTIME_FILES + (EVR_VRAPI,)):
            return os.path.abspath(d)
    raise PatchError("The EchoQuestXR runtime isn't here. Put " +
                     ", ".join(RUNTIME_FILES + FRAME_RUNTIME_FILES + (EVR_VRAPI,)) +
                     " in patcher/runtime/, or build them: python runtime/build.py --lib-only")


def inspect(apk):
    """Checks this is an Echo VR Quest APK. Returns a short description."""
    try:
        z = zipfile.ZipFile(apk)
    except (zipfile.BadZipFile, OSError) as e:
        raise PatchError(f"Not an APK (zip): {e}")
    with z:
        names = set(z.namelist())
        for need in ("AndroidManifest.xml", LIB + "libr15.so", LIB + "libvrapi.so"):
            if need not in names:
                raise PatchError(f"This isn't an Echo VR Quest APK: {need} is missing.")
        if LIB + "libvrapi_real.so" in names:
            raise PatchError("This APK has the EchoQuestXR logger in it. Start from an original Echo VR APK.")
        vrapi = hashlib.sha256(z.read(LIB + "libvrapi.so")).hexdigest()
        if LIB + EVR_LOADER in names:
            return "Echo VR with EVR-Runtime (build 4987566)"
        if LIB + "libopenxr_loader.so" in names:
            return "already patched for OpenXR: it will be patched again with this runtime"
        if vrapi != META_VRAPI_SHA256:
            return "Echo VR, but with a libvrapi.so this patcher hasn't seen (it was made for build 4987566)"
        return "Echo VR Quest APK with Meta's VrApi 1.1.40 (build 4987566 or compatible)"


def is_nevr(apk):
    """True for nevr-runtime's Echo VR (its runtime is libovrplatformloader.so, over Meta's loader)."""
    try:
        with zipfile.ZipFile(apk) as z:
            return LIB + NEVR_PLATFORM_ORIG in z.namelist()
    except (zipfile.BadZipFile, OSError):
        return False


def is_evr(apk):
    """True for an Echo VR with EVR-Runtime in it (what evr.py makes)."""
    try:
        with zipfile.ZipFile(apk) as z:
            return LIB + EVR_LOADER in z.namelist()
    except (zipfile.BadZipFile, OSError):
        return False


def built_info(apk):
    """What an APK chosen as "the OpenXR version you made earlier" is: 'quest', 'frame' or 'pico'.
    Raises PatchError if it isn't an EchoQuestXR build (an original Echo VR APK has no LAUNCHER
    entry, so Lepton on Steam Frame won't start it: "APP_ACTIVITY is empty")."""
    try:
        z = zipfile.ZipFile(apk)
    except (zipfile.BadZipFile, OSError) as e:
        raise PatchError(f"Not an APK (zip): {e}")
    with z:
        names = set(z.namelist())
        if "AndroidManifest.xml" not in names or LIB + "libr15.so" not in names:
            raise PatchError("This isn't an Echo VR APK.")
        if LIB + "libopenxr_loader.so" not in names or LIB + "libvrapi.so" not in names \
                or hashlib.sha256(z.read(LIB + "libvrapi.so")).hexdigest() == META_VRAPI_SHA256:
            raise PatchError("This is an original Echo VR APK, not the OpenXR version: make it in the step before.")
        manifest = axml.Manifest(z.read("AndroidManifest.xml"))
        if manifest.index("android.intent.category.LAUNCHER") < 0:
            raise PatchError("This APK has no launcher entry (Steam Frame won't start it): make it again.")
        if manifest.index(axml.PICO_VR_CATEGORY) >= 0:
            return "pico"
        what, find, at, new = FRAME_CODE_PATCHES[0]   # the Vulkan 1.0 fix: only the Frame build has it
        find, new = bytes.fromhex(find), bytes.fromhex(new)
        if z.read(LIB + "libr15.so").find(find[:at] + new + find[at + len(new):]) >= 0:
            return "frame"
        return "quest"


# ---------------------------------------------------------------------------
# signing
# ---------------------------------------------------------------------------
def new_key():
    """A fresh RSA-2048 key and a self-signed certificate (30 years) with a random name."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    tag = secrets.token_hex(4)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"EchoQuestXR {tag}"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "EchoQuestXR user key")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=365 * 30))
            .sign(key, hashes.SHA256()))
    return key, cert


def load_key(path):
    """(key, cert) from a .signing-key.pem this patcher wrote earlier, or None."""
    try:
        data = open(path, "rb").read()
        key = serialization.load_pem_private_key(data, password=None)
        cert = x509.load_pem_x509_certificate(data)
    except (OSError, ValueError):
        return None
    if cert.public_key().public_numbers() != key.public_key().public_numbers():
        return None
    return key, cert


def _b64_digest(data):
    return base64.b64encode(hashlib.sha384(data).digest()).decode()


def _line(name, value):
    """A manifest line, wrapped at 72 bytes with continuation lines (JAR format)."""
    raw = f"{name}: {value}".encode()
    out = raw[:70] + b"\r\n"
    for i in range(70, len(raw), 69):
        out += b" " + raw[i:i + 69] + b"\r\n"
    return out


def jar_signature(entries, key, cert):
    """MANIFEST.MF, CERT.SF and CERT.RSA for [(name, data)], SHA-384 (as the Quest test builds use)."""
    main = b"Manifest-Version: 1.0\r\n" + _line("Created-By", "EchoQuestXR patcher") + b"\r\n"
    sections = [(n, _line("Name", n) + _line("SHA-384-Digest", _b64_digest(d)) + b"\r\n") for n, d in entries]
    manifest = main + b"".join(s for _, s in sections)
    sf = (b"Signature-Version: 1.0\r\n" + _line("Created-By", "EchoQuestXR patcher") +
          _line("SHA-384-Digest-Manifest", _b64_digest(manifest)) +
          _line("SHA-384-Digest-Manifest-Main-Attributes", _b64_digest(main)) + b"\r\n")
    for n, s in sections:
        sf += _line("Name", n) + _line("SHA-384-Digest", _b64_digest(s)) + b"\r\n"
    rsa_block = (pkcs7.PKCS7SignatureBuilder().set_data(sf).add_signer(cert, key, hashes.SHA384())
                 .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary, pkcs7.PKCS7Options.DetachedSignature,
                                                   pkcs7.PKCS7Options.NoCapabilities]))
    return manifest, sf, rsa_block


# ---------------------------------------------------------------------------
# writing
# ---------------------------------------------------------------------------
def _aligned(zout, info, data, align):
    """Writes a STORED entry with its data aligned (zipalign's padding extra field, 0xD935)."""
    offset = zout.fp.tell()
    header = 30 + len(info.filename.encode()) + 6
    pad = (-(offset + header)) % align
    info.extra = (0xD935).to_bytes(2, "little") + (2 + pad).to_bytes(2, "little") + align.to_bytes(2, "little") + b"\0" * pad
    zout.writestr(info, data)


def relocate(data, new_dir):
    """Every MEDIA_DIR in a library's bytes, pointed at new_dir (shorter, so each string keeps
    its place: what follows the path moves up and the freed bytes become zeros). Returns
    (new bytes, count)."""
    old, new = MEDIA_DIR.encode(), new_dir.encode()
    if len(new) > len(old):
        raise PatchError(f"{new_dir} is longer than {MEDIA_DIR}, so it can't replace it in place")
    data = bytearray(data)
    count, i = 0, data.find(old)
    while i >= 0:
        end = data.index(0, i)   # the end of this string
        rest = bytes(data[i + len(old):end])
        data[i:end] = new + rest + b"\0" * (len(old) - len(new))
        count += 1
        i = data.find(old, i + len(new) + len(rest))
    return bytes(data), count


def frame_code(data, log=print, patches=None, lib="libr15.so"):
    """A library with code patches applied (FRAME_CODE_PATCHES for libr15.so)."""
    data = bytearray(data)
    for what, find, at, new in (FRAME_CODE_PATCHES if patches is None else patches):
        find, new = bytes.fromhex(find), bytes.fromhex(new)
        done = find[:at] + new + find[at + len(new):]   # the same code with this patch in it
        i = data.find(find)
        if i < 0 and data.count(done) == 1:
            # nevr-runtime's newer APKs ship some of these changes already
            log(f"  {lib}: already in this APK: {what}")
            continue
        if i < 0 or data.find(find, i + 1) >= 0:
            raise PatchError(f"Couldn't find the code to change in {lib} ({what}); "
                             "the Steam Frame build is made for Echo VR build 4987566")
        data[i + at:i + at + len(new)] = new
        log(f"  {lib}: {what}")
    return bytes(data)


# Echo's settings menu, and the row EchoQuestXR adds to its GRAPHICS page (Steam Frame and Pico builds,
# where the runtime does the foveation): "Foveated Rendering" on or off. It uses the adaptive
# resolution setting, which Echo saves but doesn't use on Android (ApplyRuntimeGfxSettings always
# calls SetEnableAutoResolution(0)); the runtime reads it from the settings file Echo saves on each
# change, about once a second, and refills its foveation maps (runtime: CheckEchoFoveation).
MENU_SETTINGS = "assets/sourcedb/rad15/json/r14/config/uisettings/menu_settings.json"
FOVEATION_ROW = {"path": "graphics|adaptiveresolution", "name": "Foveated Rendering", "value": True,
                 "type": "NAMED FLAG", "falsestr": "Off", "truestr": "On"}


def menu_settings(data, log=print):
    """Echo's menu_settings.json with the Foveated Rendering row on its GRAPHICS page: nevr's, after its
    Texture Resolution, or a page of its own at the end (the original's are GRAPHICS (1/3) to (3/3), for
    the PC; EVR-Runtime's page is added at the end too). Unchanged if it's already there."""
    import json
    menu = json.loads(data.decode("utf-8-sig"))
    pages = [p for p in menu.get("pages", []) if p.get("name") == "GRAPHICS"]
    if not menu.get("pages"):
        raise PatchError("Echo's settings menu has no pages")
    if not pages:
        for p in menu["pages"]:   # the PC's Auto Resolution is the same setting: one row for it is enough
            if "rows" in p:
                p["rows"] = [r for r in p["rows"] if r.get("path") != FOVEATION_ROW["path"]]
        pages = [{"name": "GRAPHICS", "rows": []}]
        menu["pages"].append(pages[0])
    rows = pages[0].setdefault("rows", [])
    if any(r.get("path") == FOVEATION_ROW["path"] for r in rows):
        return data
    rows.append(dict(FOVEATION_ROW))
    log("  menu_settings.json: GRAPHICS page has Foveated Rendering (on/off, in game)")
    return json.dumps(menu, indent=4).encode("utf-8")


def evr_changes(z, runtime, log=print, data_dir=None, frame_fixes=False, pico=False):
    """changes() for an Echo VR with EVR-Runtime in it (evr.py; z: the open APK). EVR-Runtime's kit already
    has the Platform SDK stand-in and the microphone change, so they stay as they are.

    With data_dir (Steam Frame) two more things in EVR-Runtime's libraries change:
    - its folder, /sdcard/Android/media/<package>/files/EVR, moves to data_dir's too. Its Rust and C++ keep
      the length of that text beside it, so the new one has the same length: more slashes mean the same path.
    - it installs itself only into a libr15.so whose md5 it knows, and the Frame's changes give that file
      another one: the md5 it has for this very file becomes that of the changed one.
    Both hold for the APK's own copy only, so the game's updater has to stay off there
    (device.prepare_evr); a new EVR-Runtime comes with the next APK made here."""
    out = {LIB + EVR_VRAPI: open(os.path.join(runtime, EVR_VRAPI), "rb").read(),
           LIB + "libopenxr_loader.so": open(os.path.join(runtime, "libopenxr_loader.so"), "rb").read(),
           "AndroidManifest.xml": axml.patch_manifest(z.read("AndroidManifest.xml"), log, pico=pico)}
    if frame_fixes or pico:
        menu = z.read(MENU_SETTINGS)
        new = menu_settings(menu, log)
        if new != menu:
            out[MENU_SETTINGS] = new
    r15 = original = z.read(LIB + "libr15.so")
    if frame_fixes:
        r15 = frame_code(r15, log)
    if data_dir:
        r15, n = relocate(r15, data_dir)
        if not n:
            raise PatchError(f"No {MEDIA_DIR} paths found to change in libr15.so")
        log(f"  libr15.so: {n} game data path(s) now {data_dir}")
        old, base = MEDIA_DIR[:-len(evr.PACKAGE)].encode(), data_dir.encode()
        if not base.endswith(b"/" + evr.PACKAGE.encode()):
            raise PatchError(f"The game data folder has to end in /{evr.PACKAGE}")
        new = base[:-len(evr.PACKAGE)].ljust(len(old), b"/")
        if len(new) != len(old):
            raise PatchError(f"{data_dir} is too long for EVR-Runtime's libraries")
        for lib in (EVR_LOADER, EVR_RUNTIME, "libovrplatformloader.so"):
            data = z.read(LIB + lib)
            if data.count(old) != 1:
                raise PatchError(f"Couldn't find EVR-Runtime's folder in {lib}: this EchoFrame doesn't know this release yet")
            out[LIB + lib] = data.replace(old, new)
            log(f"  {lib}: its folder is in {data_dir} too")
    if r15 != original:
        out[LIB + "libr15.so"] = r15
        was, now = (hashlib.md5(b).hexdigest().encode() for b in (original, r15))
        data = out.get(LIB + EVR_RUNTIME) or z.read(LIB + EVR_RUNTIME)
        if data.count(was) != 1:
            raise PatchError("EVR-Runtime doesn't name this libr15.so: this EchoFrame doesn't know this release yet")
        out[LIB + EVR_RUNTIME] = data.replace(was, now)
        log(f"  {EVR_RUNTIME}: knows the changed libr15.so")
    return out


def changes(apk, runtime, log=print, data_dir=None, frame_fixes=False, standin_mic=False, pico=False):
    """{entry name: new bytes}: every change EchoQuestXR makes to an Echo VR APK. data_dir:
    where Echo reads its game data instead of /sdcard/Android/media/<package>; frame_fixes:
    FRAME_CODE_PATCHES and FRAME_RUNTIME_FILES. The Steam Frame build does both (FRAME_DATA_DIR).
    standin_mic (testing the Frame's microphone path on a Quest): only the Platform SDK stand-in
    and FRAME_PNSOVR_PATCHES, so voice goes through the stand-in's microphone. pico: the Pico build:
    the stand-in (PICO OS has no Meta services either) and Pico's VR launch entries in the manifest;
    game data stays in /sdcard/Android/media/<package> as on a Quest."""
    if is_evr(apk):
        with zipfile.ZipFile(apk) as z:
            return evr_changes(z, runtime, log, data_dir, frame_fixes, pico)
    standin = frame_fixes or standin_mic or pico
    out = {LIB + f: open(os.path.join(runtime, f), "rb").read() for f in RUNTIME_FILES}
    with zipfile.ZipFile(apk) as z:
        names = set(z.namelist())
        out["AndroidManifest.xml"] = axml.patch_manifest(z.read("AndroidManifest.xml"), log, pico=pico)
        if frame_fixes:
            out[LIB + "libr15.so"] = frame_code(z.read(LIB + "libr15.so"), log)
        if (frame_fixes or pico) and MENU_SETTINGS in names:
            menu = menu_settings(z.read(MENU_SETTINGS), log)
            if menu != z.read(MENU_SETTINGS):
                out[MENU_SETTINGS] = menu
        if standin:
            for f in FRAME_RUNTIME_FILES:
                nevr = f == "libovrplatformloader.so" and LIB + NEVR_PLATFORM_ORIG in names
                out[LIB + (NEVR_PLATFORM_ORIG if nevr else f)] = open(os.path.join(runtime, f), "rb").read()
            if LIB + "libpnsovr.so" in names:
                out[LIB + "libpnsovr.so"] = frame_code(z.read(LIB + "libpnsovr.so"), log, FRAME_PNSOVR_PATCHES,
                                                       "libpnsovr.so")
            if LIB + NEVR_PLATFORM_ORIG in names:
                log(f"  {NEVR_PLATFORM_ORIG}: EchoQuestXR's Platform SDK stand-in under the nevr runtime "
                    "(Meta's needs Horizon OS)")
            else:
                log("  libovrplatformloader.so: EchoQuestXR's Platform SDK stand-in (Meta's needs Horizon OS)")
        if data_dir:
            total = 0
            for lib in DATA_DIR_LIBS:
                if lib == "libovrplatformloader.so" and LIB + NEVR_PLATFORM_ORIG not in names:
                    continue   # Meta's loader or the stand-in, not the nevr runtime
                if LIB + lib in names:
                    out[LIB + lib], n = relocate(out.get(LIB + lib) or z.read(LIB + lib), data_dir)
                    log(f"  {lib}: {n} game data path(s) now {data_dir}")
                    total += n
            if not total:
                raise PatchError(f"No {MEDIA_DIR} paths found to change: is this a community-patched Echo VR APK?")
    return out


def patch(apk, out, log=print, data_dir=None, frame=False, standin_mic=False, pico=False):
    """frame: the Steam Frame build (game data in FRAME_DATA_DIR unless data_dir says otherwise,
    the Vulkan fixes, the Platform SDK stand-in). standin_mic: a Quest build with the Frame's
    microphone path (the stand-in), for testing it on a Quest. pico: the Pico build (see changes)."""
    if frame and pico:
        raise PatchError("A build is for the Steam Frame or for Pico, not both.")
    log(f"Reading {apk}")
    log(f"  {inspect(apk)}")
    runtime = find_runtime()
    log(f"Runtime: {runtime}")
    try:
        replace = changes(apk, runtime, log, data_dir or (FRAME_DATA_DIR if frame else None), frame_fixes=frame,
                          standin_mic=standin_mic, pico=pico)
    except axml.AxmlError as e:
        raise PatchError(f"Couldn't update AndroidManifest.xml: {e}")

    entries = []   # (ZipInfo, data), signature files dropped
    with zipfile.ZipFile(apk) as zin:
        template = zin.getinfo(LIB + "libvrapi.so")
        for info in zin.infolist():
            n = info.filename
            if n.startswith("META-INF/") and (n.upper().endswith(SIGNATURE_FILES) or n.upper() == "META-INF/MANIFEST.MF"):
                continue
            new = zipfile.ZipInfo(n, info.date_time)
            new.compress_type, new.external_attr = info.compress_type, info.external_attr
            if n in replace and n != LIB + "libopenxr_loader.so":
                log(f"  replaced {n}")
            entries.append((new, replace.pop(n) if n in replace else zin.read(n)))
    for n, data in replace.items():   # libopenxr_loader.so (new)
        info = zipfile.ZipInfo(n, template.date_time)
        info.compress_type, info.external_attr = template.compress_type, template.external_attr
        entries.append((info, data))
        log(f"  added {n}")

    key_path = os.path.splitext(out)[0] + ".signing-key.pem"
    reused = load_key(key_path)
    if reused:
        # your own earlier key for this APK: Android (and Lepton) then update Echo in place
        # instead of uninstalling it, which would delete its app data (on the Frame, the
        # game data too)
        log(f"Reusing your signing key {os.path.basename(key_path)} (so this updates Echo and keeps its data)")
        key, cert = reused
    else:
        log("Generating a new random signing key...")
        key, cert = new_key()
    fingerprint = cert.fingerprint(hashes.SHA256()).hex()
    manifest, sf, rsa_block = jar_signature([(i.filename, d) for i, d in entries if not i.is_dir()], key, cert)

    tmp = out + ".partial"
    with zipfile.ZipFile(tmp, "w") as zout:
        stamp = entries[0][0].date_time if entries else (2026, 1, 1, 0, 0, 0)
        for name, data in (("META-INF/MANIFEST.MF", manifest), ("META-INF/CERT.SF", sf), ("META-INF/CERT.RSA", rsa_block)):
            info = zipfile.ZipInfo(name, stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(info, data)
        for info, data in entries:
            if info.compress_type == zipfile.ZIP_STORED:
                _aligned(zout, info, data, 4096 if info.filename.endswith(".so") else 4)
            else:
                zout.writestr(info, data)
    os.replace(tmp, out)

    if not reused:
        with open(key_path, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
            f.write(cert.public_bytes(serialization.Encoding.PEM))
    log(f"Wrote {out} ({os.path.getsize(out) // (1024 * 1024)} MB)")
    log(f"Signing key: {key_path}")
    log(f"Key fingerprint (SHA-256): {fingerprint}")
    return out, key_path, fingerprint


def main():
    ap = argparse.ArgumentParser(description="Patch an Echo VR Quest APK to run on OpenXR.")
    ap.add_argument("apk", nargs="?", help="Echo VR Quest APK (default: download the original and the current EVR-Runtime)")
    ap.add_argument("-o", "--out")
    ap.add_argument("--frame", action="store_true",
                    help=f"Steam Frame build: game data in {FRAME_DATA_DIR}, Vulkan fixes for its driver, "
                         "Platform SDK stand-in")
    ap.add_argument("--pico", action="store_true",
                    help="Pico build (PICO OS): Platform SDK stand-in, Pico's VR launch entries")
    ap.add_argument("--data-dir", help="game data folder to use instead (testing)")
    ap.add_argument("--standin-mic", action="store_true",
                    help="Quest build with the Steam Frame's microphone path (Platform SDK stand-in), for testing")
    ap.add_argument("--beta", action="store_true", help="download EVR-Runtime's beta release instead of the stable one")
    a = ap.parse_args()
    suffix = "_openxr_frame.apk" if a.frame else "_openxr_pico.apk" if a.pico else "_openxr.apk"
    if not a.apk:
        import device
        try:
            a.apk, _ = device.download_quest_apk(progress=lambda f, t: print(f"\r{t:<70}", end="", flush=True), beta=a.beta)
            print()
        except Exception as e:
            sys.exit(f"error: couldn't download Echo VR: {e}")
        out = a.out or os.path.join(os.getcwd(), "echovr" + suffix)   # a fixed name: your key is reused next time
    else:
        out = a.out or os.path.splitext(a.apk)[0] + suffix
    try:
        patch(a.apk, out, data_dir=a.data_dir, frame=a.frame, standin_mic=a.standin_mic, pico=a.pico)
    except PatchError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()

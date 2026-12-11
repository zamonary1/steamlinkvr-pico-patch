"""Command line interface: inspect an APK, patch it, sign it, install it."""

from __future__ import annotations

import argparse
import hashlib
import os
import sys

from . import apk, dexfile, runtime, scene, settings

DEFAULT_APK = os.path.expanduser(
    "~/.local/share/Steam/steamapps/common/SteamVR/drivers/vrlink/"
    "resources/android-steamlinkvr-release.apk"
)
SCENE = apk.LIB_DIR + "libvrlink_scene.so"
RUNTIME = apk.LIB_DIR + "libpxrruntime.so"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dex_entries(files) -> list:
    return sorted(n for n in files
                  if n.startswith("classes") and n.endswith(".dex"))


# --------------------------------------------------------------------------- #
# --info
# --------------------------------------------------------------------------- #

def show_info(path: str) -> int:
    files = apk.members(path)
    print("APK    : %s" % path)
    print("members: %d" % len(files))
    scene_bytes = files.get(SCENE)
    if not scene_bytes:
        print("error: %s not found in the APK" % SCENE)
        return 1
    print("scene  : sha256 %s" % _sha(scene_bytes))
    try:
        facts = scene.describe(scene_bytes)
    except Exception as exc:                      # noqa: BLE001 - report, never crash
        print("scene  : cannot read (%s)" % exc)
        return 1
    for key, value in facts.items():
        print("  %-18s %s" % (key, "yes" if value is True else
                              "no" if value is False else value))
    patched = not any(v for k, v in facts.items()
                      if k in ("swapchain_load", "atlas_guess", "third_layer_push"))
    print("  %-18s %s" % ("state", "patched" if patched else "stock"))

    for entry in _dex_entries(files):
        data = files[entry]
        try:
            sites = dexfile.find_delay_sites(__import__(
                "slvr.formats", fromlist=["Dex"]).Dex(data))
        except Exception as exc:                  # noqa: BLE001
            print("%-7s: cannot read (%s)" % (entry, exc))
            continue
        if sites:
            for site in sites:
                print("%-7s: %s.%s delay %d ms"
                      % (entry, site["class"].split("/")[-1].rstrip(";"),
                         site["method"], site["value"]))
        else:
            print("%-7s: no postDelayed site" % entry)

    rt = files.get(RUNTIME)
    print("runtime: %s" % ("bundled" if rt else "not bundled (system runtime)"))
    if rt:
        elf = runtime.ELF(rt)
        text = runtime.Text(elf)
        sites = runtime.find_resume_site(text)
        print("  resume site        %s" % (["%#x" % s for s in sites] or "not found"))
    return 0


# --------------------------------------------------------------------------- #
# patching
# --------------------------------------------------------------------------- #

def run(args) -> int:
    src = args.apk or DEFAULT_APK
    if not os.path.isfile(src):
        raise SystemExit("error: APK not found: %s" % src)
    dst = args.output or (os.path.splitext(src)[0] + "-patched.apk")
    if os.path.abspath(dst) == os.path.abspath(src):
        raise SystemExit("error: refusing to overwrite the input APK")

    print("input : %s" % src)
    files = apk.members(src)
    report = {"applied": 0, "skipped": []}

    # ---- scene library ----------------------------------------------------
    lib = files.get(SCENE)
    if lib is None:
        raise SystemExit("error: %s not found in the APK" % SCENE)
    print("scene : sha256 %s" % _sha(lib))
    print("patching libvrlink_scene.so (eye buffer %d, atlas mode %d)"
          % (args.eye_size, args.atlas_mode))
    new_lib, scene_report = scene.patch(lib, args.eye_size, args.atlas_mode,
                                       verbose=not args.quiet)
    report["applied"] += scene_report["applied"]
    if scene_report["applied"] == 0 and not args.force:
        raise SystemExit("error: nothing matched in libvrlink_scene.so; this build "
                         "is unknown. Inspect it with --info, or pass --force")
    files[SCENE] = new_lib

    # ---- dex --------------------------------------------------------------
    for entry in _dex_entries(files):
        print("patching %s" % entry)
        new_dex, dex_report = dexfile.patch(files[entry], args.dex_delay,
                                           verbose=not args.quiet)
        files[entry] = new_dex
        report["applied"] += dex_report["applied"]
        if not dex_report["applied"]:
            report["skipped"].append("%s (no postDelayed site)" % entry)

    # ---- bundled Pico libraries ------------------------------------------
    if args.bundle_libs:
        print("bundling libraries from %s" % args.bundle_libs)
        for name in sorted(os.listdir(args.bundle_libs)):
            if not name.endswith(".so"):
                continue
            with open(os.path.join(args.bundle_libs, name), "rb") as fh:
                files[apk.LIB_DIR + name] = fh.read()
            print("    %s" % name)

    # ---- system runtime ---------------------------------------------------
    if args.patch_runtime and RUNTIME in files:
        print("patching libpxrruntime.so")
        new_rt, rt_report = runtime.patch(files[RUNTIME], verbose=not args.quiet)
        files[RUNTIME] = new_rt
        report["applied"] += rt_report["applied"]
        if not rt_report["applied"]:
            report["skipped"].append("libpxrruntime.so (no RESUME site)")

    # ---- write / sign / install ------------------------------------------
    unsigned = dst + ".unsigned"
    print("writing %s" % unsigned)
    apk.write(files, unsigned)
    if args.no_sign:
        os.replace(unsigned, dst)
    else:
        print("signing")
        apk.sign(unsigned, dst, args.keystore)
        os.unlink(unsigned)
    print("done   : %s (%d bytes)" % (dst, os.path.getsize(dst)))

    if args.install:
        apk.install(dst, args.serial)

    # ---- host side --------------------------------------------------------
    if args.set_vrsettings:
        cfg = args.vrsettings or settings.find()
        if not cfg:
            print("warning: steamvr.vrsettings not found; set it by hand:")
            print("  driver_vrlink.foveationMode = %d"
                  % (1 if args.atlas_mode == 2 else 0))
            if args.atlas_mode == 2:
                print("  driver_vrlink.nonFoveatedStreamFormatWidth = %d"
                      % args.stream_width)
        else:
            settings.configure(cfg, args.atlas_mode, args.stream_width,
                               verbose=not args.quiet)

    print()
    summary = "applied %d edit(s)" % report["applied"]
    if report["skipped"]:
        summary += "; skipped: " + ", ".join(report["skipped"])
    print(summary)
    return 0


# --------------------------------------------------------------------------- #
# argument parsing
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="patch.py",
        description="Make Steam Link VR fill the Pico 4 panel and raise the stream "
                    "resolution. Works on any Steam Link VR APK: every patch is "
                    "located by symbol/instruction shape, not by an address.")
    ap.add_argument("apk", nargs="?", default=None,
                    help="input APK (default: the one bundled with SteamVR)")
    ap.add_argument("-o", "--output", default=None, help="output APK")
    ap.add_argument("--eye-size", type=int, default=2112,
                    help="eye buffer size the stream swapchain is set to (default 2112)")
    ap.add_argument("--atlas-mode", type=int, default=0, choices=(0, 2),
                    help="atlas layout the host encodes: 0 = 4 slices stacked "
                         "(default, foveationMode 0/2), 2 = 2 rows (foveationMode 1/3)")
    ap.add_argument("--stream-width", type=int, default=2112,
                    help="stream width requested in atlas mode 2 (default 2112)")
    ap.add_argument("--dex-delay", type=int, default=4000,
                    help="delay in ms for the client's home->return cycle "
                         "(default 4000, old firmware needs it)")
    ap.add_argument("--pull-libs", metavar="DIR",
                    help="pull the Pico OpenXR libraries from a connected headset")
    ap.add_argument("--bundle-libs", metavar="DIR",
                    help="add every .so from DIR to lib/arm64-v8a/")
    ap.add_argument("--patch-runtime", action="store_true",
                    help="also apply the RESUME fix to a bundled libpxrruntime.so")
    ap.add_argument("--serial", default=None, help="adb serial")
    ap.add_argument("--set-vrsettings", action="store_true",
                    help="write driver_vrlink.foveationMode (and the mode-2 width) "
                         "so the host packs the atlas the client expects")
    ap.add_argument("--vrsettings", metavar="PATH",
                    help="steamvr.vrsettings to edit (default: autodetect)")
    ap.add_argument("--info", action="store_true", help="inspect only, patch nothing")
    ap.add_argument("--ks", "--keystore", dest="keystore",
                    default=os.path.abspath("debug.keystore"),
                    help="signing keystore (created if missing)")
    ap.add_argument("--no-sign", action="store_true", help="skip zipalign/apksigner")
    ap.add_argument("--install", action="store_true", help="adb install -r the result")
    ap.add_argument("--force", action="store_true",
                    help="continue even if a rule did not match")
    ap.add_argument("-q", "--quiet", action="store_true")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    src = args.apk or DEFAULT_APK
    if args.info:
        return show_info(src)
    if args.pull_libs:
        apk.pull_pico_libs(args.pull_libs, args.serial)
        if not args.apk and not args.bundle_libs:
            return 0
    return run(args)

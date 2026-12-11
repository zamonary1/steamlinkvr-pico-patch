"""APK plumbing: read/write members, re-align, sign, install, pull Pico libs."""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile

LIB_DIR = "lib/arm64-v8a/"

# The libraries the app must find next to itself when it is side-loaded on old
# firmware (there the system runtime is not exposed through active_runtime.json).
PICO_LIBS = (
    "libpxrruntime.so",
    "libpxrloader.so",          # pulled as libpxrloader.so, stored as loader
    "libpxrcompositor.so",
    "libpxrplugin.so",
    "libpxrinputmanager.so",
    "libguardian_plugin.so",
    "libmrservice_plugin.so",
    "libmrEngineClient.so",
)
PICO_LIB_RENAME = {"libpxrloader.so": "libopenxr_loader.so"}


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #

def members(path: str):
    """{name: bytes} for every member of an APK."""
    with zipfile.ZipFile(path) as z:
        return {item.filename: z.read(item.filename) for item in z.infolist()}


def write(files: dict, path: str) -> None:
    """Write an APK from {name: bytes}, keeping a sane order (libs first)."""
    order = sorted(files, key=lambda n: (not n.startswith("lib/"), n != "classes.dex", n))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name in order:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            z.writestr(info, files[name])


# --------------------------------------------------------------------------- #
# tools
# --------------------------------------------------------------------------- #

def find_tool(name: str):
    candidates = []
    env = os.environ.get("ANDROID_BUILD_TOOLS")
    if env:
        candidates.append(os.path.join(env, name))
    for root in (os.path.expanduser("~/Android/Sdk/build-tools"),
                 os.path.expanduser("~/AndroidSDK/build-tools"),
                 "/usr/lib/android-sdk/build-tools",
                 "/opt/android-sdk/build-tools"):
        if os.path.isdir(root):
            for sub in sorted(os.listdir(root), reverse=True):
                candidates.append(os.path.join(root, sub, name))
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return shutil.which(name)


def ensure_keystore(path: str) -> None:
    if os.path.exists(path):
        return
    keytool = shutil.which("keytool")
    if not keytool:
        raise SystemExit("error: no keystore and keytool not found; pass --ks")
    print("  creating debug keystore %s" % path)
    subprocess.run([keytool, "-genkeypair", "-keystore", path,
                    "-alias", "androiddebugkey", "-storepass", "android",
                    "-keypass", "android", "-dname", "CN=Android Debug,O=Android,C=US",
                    "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def sign(unsigned: str, signed: str, keystore: str) -> None:
    zipalign = find_tool("zipalign")
    apksigner = find_tool("apksigner")
    if not zipalign or not apksigner:
        raise SystemExit("error: zipalign/apksigner not found; set ANDROID_BUILD_TOOLS")
    ensure_keystore(keystore)
    aligned = unsigned + ".aligned"
    print("  zipalign -p 4")
    subprocess.run([zipalign, "-f", "-p", "4", unsigned, aligned], check=True)
    print("  apksigner sign")
    subprocess.run([apksigner, "sign", "--ks", keystore,
                    "--ks-pass", "pass:android", "--key-pass", "pass:android",
                    "--ks-key-alias", "androiddebugkey", aligned],
                   check=True, stdout=subprocess.DEVNULL)
    os.replace(aligned, signed)
    if os.path.exists(aligned + ".idsig"):
        os.unlink(aligned + ".idsig")


def install(apk: str, serial: str | None = None) -> int:
    adb = shutil.which("adb")
    if not adb:
        raise SystemExit("error: adb not found")
    cmd = [adb] + (["-s", serial] if serial else [])
    print("  adb install -r -d")
    rc = subprocess.run(cmd + ["install", "-r", "-d", apk]).returncode
    if rc != 0:
        print("  install failed (rc=%d); if the signature differs run:" % rc)
        print("    adb uninstall com.valvesoftware.steamlinkvr")
        print("    adb install %s" % apk)
    return rc


# --------------------------------------------------------------------------- #
# Pico runtime libraries (only needed on old firmware)
# --------------------------------------------------------------------------- #

def pull_pico_libs(dest_dir: str, serial: str | None = None) -> list:
    """Extract the system OpenXR runtime libraries from the headset."""
    adb = shutil.which("adb")
    if not adb:
        raise SystemExit("error: adb not found")
    cmd = [adb] + (["-s", serial] if serial else [])
    os.makedirs(dest_dir, exist_ok=True)
    apk = os.path.join(dest_dir, "XRRuntime.apk")
    print("  pulling /system/priv-app/XRRuntime/XRRuntime.apk")
    subprocess.run(cmd + ["pull", "/system/priv-app/XRRuntime/XRRuntime.apk", apk],
                   check=True, stdout=subprocess.DEVNULL)
    written = []
    with zipfile.ZipFile(apk) as z:
        names = set(z.namelist())
        for lib in PICO_LIBS:
            entry = LIB_DIR + lib
            if entry not in names:
                print("    %-26s missing" % lib)
                continue
            out = os.path.join(dest_dir, PICO_LIB_RENAME.get(lib, lib))
            with open(out, "wb") as fh:
                fh.write(z.read(entry))
            written.append(out)
            print("    %-26s -> %-24s %8d bytes"
                  % (lib, os.path.basename(out), os.path.getsize(out)))
    os.unlink(apk)
    return written

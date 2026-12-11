"""SteamVR settings helper.

The host driver decides how the stream atlas is packed from a plain SteamVR
setting (see README, "why 1088"):

    driver_vrlink.foveationMode 0 or 2 -> atlas w x 4h, stream capped at 1088
    driver_vrlink.foveationMode 1 or 3 -> atlas w x 2h, stream capped at 2176

The file is JSON but may contain bytes that are not valid UTF-8, so everything
here works on ``bytes`` and never decodes the whole document.
"""

from __future__ import annotations

import os
import shutil

CANDIDATES = (
    os.path.expanduser("~/.steam/steam/config/steamvr.vrsettings"),
    os.path.expanduser("~/.local/share/Steam/config/steamvr.vrsettings"),
)


def find():
    for path in CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def _block(data: bytes, key: bytes):
    """(start, end) of the {...} body that belongs to "key": {...}."""
    head = b'"' + key + b'"'
    i = data.find(head)
    if i < 0:
        return None
    j = data.find(b"{", i)
    if j < 0:
        return None
    depth = 0
    for k in range(j, len(data)):
        c = data[k:k + 1]
        if c == b"{":
            depth += 1
        elif c == b"}":
            depth -= 1
            if depth == 0:
                return j, k + 1
    return None


def _set(block: bytes, name: bytes, value: int) -> bytes:
    key = b'"' + name + b'"'
    i = block.find(key)
    if i < 0:
        return block[:1] + b'\n      "%s" : %d,' % (name, value) + block[1:]
    colon = block.find(b":", i)
    if colon < 0:
        raise SystemExit("error: malformed vrsettings entry %s" % name.decode())
    end = colon + 1
    while end < len(block) and block[end:end + 1] in b" \t":
        end += 1
    stop = end
    while stop < len(block) and block[stop:stop + 1] not in b",}":
        stop += 1
    return block[:end] + str(value).encode() + block[stop:]


def configure(path: str, atlas_mode: int, stream_width: int, verbose: bool = True) -> bool:
    """Write foveationMode (and the mode-2 width).  True if the file changed."""
    with open(path, "rb") as fh:
        data = fh.read()
    span = _block(data, b"driver_vrlink")
    if span is None:
        raise SystemExit('error: no "driver_vrlink" section in %s' % path)
    start, end = span
    block = data[start:end]

    foveation = 1 if atlas_mode == 2 else 0
    block = _set(block, b"foveationMode", foveation)
    if atlas_mode == 2:
        block = _set(block, b"nonFoveatedStreamFormatWidth", stream_width)

    out = data[:start] + block + data[end:]
    if out == data:
        if verbose:
            print("  vrsettings already configured (%s)" % path)
        return False
    shutil.copyfile(path, path + ".bak-sharp")
    with open(path, "wb") as fh:
        fh.write(out)
    if verbose:
        print("  vrsettings: foveationMode %d%s -> %s"
              % (foveation,
                 ", nonFoveatedStreamFormatWidth %d" % stream_width if atlas_mode == 2 else "",
                 path))
        print("              restart SteamVR so vrserver re-reads it")
    return True

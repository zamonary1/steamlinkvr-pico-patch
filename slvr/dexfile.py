"""DEX patch: delay the client's home->return cycle.

On Pico OS 5.8.x the system only reports "activity resumed" about 2.2 s after the
VR activity starts, because the frontend registers its lifecycle callbacks late.
The Steam Link client schedules its home->return cycle earlier than that, so the
resume arrives too late and the OpenXR session stays in IDLE: the loading ring.

The store build calls ``Handler.postDelayed(runnable, 300)`` from
``VRLink.onCreate``.  Instead of matching those bytes, we look up the
``postDelayed`` method index and find the literal that is pushed right before the
call, which survives obfuscation and method moves.
"""

from __future__ import annotations

import hashlib
import zlib

from .formats import Dex

CONST_4 = 0x12
CONST_16 = 0x13
CONST = 0x14
CONST_WIDE_16 = 0x16
INVOKE_OPS = set(range(0x6E, 0x73)) | set(range(0x74, 0x79))

MIN_DELAY = 50              # ms; below this it is not a scheduling delay
MAX_DELAY = 6000            # ms


def _method_named(dex: Dex, wanted: str):
    """Every method index whose name is *wanted*: [(idx, class_descriptor)]."""
    out = []
    for idx in range(dex.method_ids_size):
        owner, name = dex.method(idx)
        if name == wanted:
            out.append((idx, owner))
    return out


def find_delay_sites(dex: Dex, wanted: str = "postDelayed"):
    """[(method_name, insns_offset, size, value, register)] for each site."""
    targets = _method_named(dex, wanted)
    if not targets:
        return []
    wanted_idx = {idx for idx, _owner in targets}
    sites = []
    for descriptor, class_data in dex.classes():
        for method_idx, code_off in dex.methods_with_code(class_data):
            _owner, name = dex.method(method_idx)
            start, words = dex.code_insns(code_off)
            raw = dex.data[start:start + len(words) * 2]
            # positions of the invoke instructions for postDelayed
            calls = []
            for pos in range(0, len(raw) - 4, 2):
                opcode = raw[pos]
                if opcode not in INVOKE_OPS:
                    continue
                method = raw[pos + 2] | (raw[pos + 3] << 8)
                if method in wanted_idx:
                    calls.append(pos)
            if not calls:
                continue
            for pos in range(0, len(raw) - 3, 2):
                opcode = raw[pos]
                if opcode == CONST_WIDE_16 or opcode == CONST_16:
                    size = 2
                    value = int.from_bytes(raw[pos + 2:pos + 4], "little", signed=True)
                elif opcode == CONST:
                    size = 4
                    value = int.from_bytes(raw[pos + 2:pos + 6], "little", signed=True)
                else:
                    continue
                if not MIN_DELAY <= value <= MAX_DELAY:
                    continue
                if not any(0 < call - pos <= 48 for call in calls):
                    continue
                sites.append({
                    "class": descriptor,
                    "method": name,
                    "offset": start + pos,
                    "size": size,
                    "value": value,
                })
    return sites


def patch(dex_bytes: bytes, delay_ms: int = 4000, verbose: bool = True):
    """Return (patched bytes, report) for one classes*.dex."""
    dex = Dex(dex_bytes)
    report = {"sites": [], "applied": 0}
    sites = find_delay_sites(dex)

    def note(target, detail):
        report["sites"].append({"target": target, "detail": detail})
        if verbose:
            print("  [T] %-40s %s" % (target, detail))

    if not sites:
        note("-", "no postDelayed site (skipped)")
        return dex_bytes, report

    # Several methods schedule delayed work; the one we need lives in the VR
    # activity.  Prefer a "VRLink" class, and refuse to guess when that is not
    # unique -- patching an unrelated delay would be worse than doing nothing.
    def simple(entry):
        return entry["class"].split("/")[-1].rstrip(";")

    preferred = [s for s in sites if simple(s) == "VRLink"]          # the activity
    if len(preferred) == 1:
        site = preferred[0]
    elif len(sites) == 1:
        site = sites[0]
    else:
        note("-", "%d candidates, none uniquely in VRLink (skipped): %s"
             % (len(sites), ", ".join(sorted({simple(s) for s in sites}))))
        return dex_bytes, report
    if site["size"] == 2 and not -(1 << 15) <= delay_ms < (1 << 15):
        note("-", "delay %d does not fit the instruction" % delay_ms)
        return dex_bytes, report
    buf = bytearray(dex_bytes)
    start = site["offset"]
    buf[start + 2:start + 2 + site["size"]] = \
        delay_ms.to_bytes(site["size"], "little", signed=True)
    # a DEX header carries SHA-1 of everything after it and an Adler-32 of
    # everything after the signature; keep both valid so dexopt does not complain
    buf[0x0C:0x20] = hashlib.sha1(buf[0x20:]).digest()
    buf[0x08:0x0C] = (zlib.adler32(bytes(buf[0x0C:])) & 0xFFFFFFFF).to_bytes(4, "little")
    report["applied"] = 1
    note("%s.%s" % (site["class"].split("/")[-1].rstrip(";"), site["method"]),
         "delay %d -> %d ms @ %#x" % (site["value"], delay_ms, start))
    return bytes(buf), report

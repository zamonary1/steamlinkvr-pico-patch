"""Patches for ``lib/arm64-v8a/libvrlink_scene.so`` (the Steam Link VR client).

Everything is located by *symbol first, instruction shape second*:

* ``QSVLRendererXR::FlipFrame(...)``      -- stream swapchain size and AtlasMode
* ``QSVLRendererXR::GetProjectionLayers`` -- the third (letterboxing) layer

Because the library keeps its mangled symbols, this survives version bumps that
move code around or change addresses; only a real code change breaks a rule, and
then the rule reports "not found" instead of patching garbage.
"""

from __future__ import annotations

import struct

from . import arm64
from .formats import ELF

MODE_STACKED = 0        # 4 slices stacked: atlas w x 4h
MODE_TWO_ROWS = 2       # 2 rows:          atlas w x 2h


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

class Function:
    """A function body addressed by (vaddr, size) inside the file."""

    def __init__(self, elf: ELF, name: str, vaddr: int, size: int):
        self.elf = elf
        self.name = name
        self.vaddr = vaddr
        self.size = size
        self.offset = elf.vaddr_to_offset(vaddr)
        self.words = list(struct.unpack_from("<%dI" % (size // 4), elf.data, self.offset))

    def pc(self, index: int) -> int:
        return self.vaddr + 4 * index

    def word(self, index: int) -> int:
        return self.words[index] if 0 <= index < len(self.words) else 0


def _find_function(elf: ELF, *needles) -> Function | None:
    """Locate a function whose symbol contains every needle."""
    candidates = []
    for name, addr, size, func in elf.symbols():
        if not func or size < 16:
            continue
        if all(n in name for n in needles):
            candidates.append((size, name, addr))
    if not candidates:
        return None
    size, name, addr = max(candidates)
    return Function(elf, name, addr, size)


# --------------------------------------------------------------------------- #
# rule 1: the stream swapchain size follows the video frame size
# --------------------------------------------------------------------------- #

def _rule_swapchain_size(fn: Function, eye_size: int):
    """Rewrite the two ``ldrh`` loads of the frame size with movz(eye_size).

    In the stock code the stream swapchain is created at the size of the video
    frame (e.g. 1088x1088).  The Pico runtime maps a projection layer 1:1 onto
    the panel, so the picture covered only 1088/2112 = 52% of it.  Making these
    two loads report the eye buffer size fixes the geometry.
    """
    loads = []
    for i, word in enumerate(fn.words):
        decoded = arm64.ldrh_imm(word)
        if decoded is None:
            continue
        rt, rn, imm = decoded
        if imm in (0xEA, 0xEC):
            loads.append((i, rt, rn, imm))

    pairs = []
    for a in range(len(loads)):
        for b in range(a + 1, len(loads)):
            i1, rt1, rn1, imm1 = loads[a]
            i2, rt2, rn2, imm2 = loads[b]
            if rn1 != rn2 or imm1 == imm2:
                continue
            if abs(4 * (i2 - i1)) > 0x40:
                continue
            pairs.append((i1, i2))
    if len(pairs) != 1:
        return None
    i1, i2 = pairs[0]
    patches = {}
    for i in (i1, i2):
        rt, _rn, _imm = arm64.ldrh_imm(fn.words[i])
        patches[fn.offset + 4 * i] = (fn.words[i], arm64.movz(rt, eye_size))
    return patches


# --------------------------------------------------------------------------- #
# rule 2: do not submit the third projection layer
# --------------------------------------------------------------------------- #

def _rule_drop_third_layer(fn: Function):
    """Skip the push of the third projection layer.

    The client pushes two projection layers and then a third one (the foveal /
    overlay layer) that letterboxed the picture.  The push is the last
    ``str xN, [xM], #8`` followed by "store end pointer" and "b epilogue", so we
    branch to that same epilogue right before the push.
    """
    hits = []
    for i, word in enumerate(fn.words):
        push = arm64.str_x_post(word)
        if push is None or push[2] != 8:
            continue
        if (fn.word(i + 1) & 0xFFC00000) != 0xF9000000:      # str x?, [x?, #imm]
            continue
        branch = arm64.b_target(fn.words[i + 2], fn.pc(i + 2))
        if branch is None:
            continue
        hits.append((i, branch))
    if not hits:
        return None
    index, target = hits[-1]                      # the third layer is the last push
    # Enter the branch a few instructions earlier, at the head of the block that
    # loads the vector end pointer ("ldr xN, [xM, #0x10]"): the code between there
    # and the push only computes the layer pointer, so skipping all of it is the
    # smallest change that keeps the vector at two entries.
    head = index
    for back in range(1, 9):
        if index - back < 0:
            break
        load = arm64.ldr_x_imm(fn.words[index - back])
        if load and load[2] == 0x10:
            head = index - back
            break
    # already patched?  either the block head itself branches to the epilogue,
    # or one of the few instructions before the push does
    for back in range(1, 9):
        if index - back < 0:
            break
        if arm64.b_target(fn.words[index - back], fn.pc(index - back)) == target:
            return None
    return {fn.offset + 4 * head: (fn.words[head], arm64.b(fn.pc(head), target))}


# --------------------------------------------------------------------------- #
# rule 3: pin AtlasMode to what the host actually encodes
# --------------------------------------------------------------------------- #

def _rule_atlas_mode(fn: Function, atlas_mode: int):
    """Force ``AtlasMode`` instead of the geometry guess.

    ``AtlasMode = (frame_ratio <= 1.5) ? 2 : 0`` is emitted as
    ``mov w8, #2`` ... ``fcmp`` ... ``csinc w25, w8, wzr, le``.
    """
    candidates = []
    for i, word in enumerate(fn.words):
        decoded = arm64.csinc_32(word)
        if decoded is None or decoded[3] != 0b1101:          # cond == LE
            continue
        _rd, rn, rm, _cond = decoded
        if rm != 31:                                          # wzr
            continue
        seen_two = False
        for back in range(1, 13):
            if i - back < 0:
                break
            previous = fn.words[i - back]
            if arm64.fcmp_reg(previous):
                continue
            mov = arm64.movz_imm(previous)
            if mov and mov[1] == 2 and mov[0] == rn:
                seen_two = True
        if seen_two:
            candidates.append(i)
    if len(candidates) != 1:
        return None
    index = candidates[0]
    rd = arm64.csinc_32(fn.words[index])[0]
    return {fn.offset + 4 * index: (fn.words[index], arm64.movz(rd, atlas_mode))}


# --------------------------------------------------------------------------- #
# public entry point
# --------------------------------------------------------------------------- #

def patch(lib: bytes, eye_size: int = 2112, atlas_mode: int = MODE_STACKED,
          verbose: bool = True):
    """Return (patched bytes, report) for libvrlink_scene.so."""
    if atlas_mode not in (MODE_STACKED, MODE_TWO_ROWS):
        raise ValueError("atlas_mode must be 0 or 2")
    elf = ELF(lib)
    buf = bytearray(lib)
    report = {"rules": [], "applied": 0}

    def note(rule, target, detail):
        report["rules"].append({"rule": rule, "target": target or "-", "detail": detail})
        if verbose:
            print("  [%s] %-26s %s" % (rule, target or "-", detail))

    flip = _find_function(elf, "QSVLRendererXR", "FlipFrame")
    layers = _find_function(elf, "QSVLRendererXR", "GetProjectionLayers")
    note("sym", "FlipFrame", flip.name if flip else "NOT FOUND")
    note("sym", "GetProjectionLayers", layers.name if layers else "NOT FOUND")

    plans = []
    if flip:
        plans.append(("P1", flip, _rule_swapchain_size(flip, eye_size)))
        plans.append(("P3", flip, _rule_atlas_mode(flip, atlas_mode)))
    if layers:
        plans.append(("P2", layers, _rule_drop_third_layer(layers)))

    for rule, fn, patches in plans:
        if not patches:
            note(rule, fn.name.split("(")[0], "pattern not found (skipped)")
            continue
        for offset, (old, new) in sorted(patches.items()):
            buf[offset:offset + 4] = new.to_bytes(4, "little")
            report["applied"] += 1
            note(rule, "%#x" % elf.offset_to_vaddr(offset), "%08x -> %08x" % (old, new))

    return bytes(buf), report


def describe(lib: bytes):
    """Quick facts about a scene library (used by --info)."""
    elf = ELF(lib)
    out = {}
    for key, needles in (("flipframe", ("QSVLRendererXR", "FlipFrame")),
                         ("layers", ("QSVLRendererXR", "GetProjectionLayers"))):
        fn = _find_function(elf, *needles)
        out[key] = ("%s @ %#x (%d bytes)" % (fn.name.split("(")[0], fn.vaddr, fn.size)
                    if fn else None)
    flip = _find_function(elf, "QSVLRendererXR", "FlipFrame")
    if flip:
        out["swapchain_load"] = bool(_rule_swapchain_size(flip, 2112))
        out["atlas_guess"] = bool(_rule_atlas_mode(flip, 0))
    layers = _find_function(elf, "QSVLRendererXR", "GetProjectionLayers")
    if layers:
        out["third_layer_push"] = bool(_rule_drop_third_layer(layers))
    return out

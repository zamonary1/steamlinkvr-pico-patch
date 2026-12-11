"""Patch for ``libpxrruntime.so`` (the Pico OpenXR system runtime).

Needed only on old firmware (Pico OS 5.8.x).  There the runtime answers a
RESUME while the session is still IDLE by calling ``upshift(READY)``, which can
never succeed (INFO -> READY is not a legal upshift), so the app stays on the
loading ring forever.  The patch replaces that impossible upshift with the legal
teardown+ready sequence the runtime itself uses for STOPPING.

The library is stripped, so the site is found by the shape of the session state
machine, not by an address:

    ldr   wD, [xR]            ; current state
    mov   w9, #1
    strb  w9, [xR, #6]
    cmp   wD, #1              ; IDLE?
    b.eq  <skip>
    cmp   wD, #6              ; already SYNCHRONIZED?
    b.ne  <the upshift path>  <- rewritten to branch into our code cave
"""

from __future__ import annotations

import struct

from . import arm64
from .formats import ELF

CAVE_SIZE = 0x24
FLAG_BASE_IMM = 0x4040      # discovered from the function, see _find_state_offset
FLAG_DELTA = 8              # the "restart requested" byte after that struct


# --------------------------------------------------------------------------- #
# scanning helpers
# --------------------------------------------------------------------------- #

class Text:
    """Word access over the executable sections of an ELF."""

    def __init__(self, elf: ELF):
        self.elf = elf
        self.data = elf.data
        self.ranges = list(elf.text_ranges())

    def read(self, vaddr: int):
        try:
            off = self.elf.vaddr_to_offset(vaddr)
        except ValueError:
            return None
        return struct.unpack_from("<I", self.data, off)[0]

    def in_text(self, vaddr: int) -> bool:
        return any(base <= vaddr < base + size for base, _o, size in self.ranges)

    def write(self, buf: bytearray, vaddr: int, word: int):
        off = self.elf.vaddr_to_offset(vaddr)
        buf[off:off + 4] = word.to_bytes(4, "little")


def _branch_target(word: int, pc: int):
    if word & 0xFC000000 != 0x14000000:
        return None
    delta = (word & 0x3FFFFFF) << 2
    if delta & 0x8000000:
        delta -= 0x10000000
    return pc + delta


def _cond_branch(word: int):
    """(cond, target) for b.cond, else None."""
    if word & 0xFF000010 != 0x54000000:
        return None
    delta = ((word >> 5) & 0x7FFFF) << 2
    if delta & 0x8000000:
        delta -= 0x10000000
    return word & 0xF, delta


def _cmp_imm(word: int):
    """(rn, imm) for ``cmp wN, #imm`` (subs wzr, wN, #imm), else None."""
    if word & 0xFF800000 != 0x71000000:
        return None
    return (word >> 5) & 0x1F, (word >> 10) & 0xFFF


def _movz(word: int):
    if word & 0x7F800000 != 0x52800000:
        return None
    return word & 0x1F, (word >> 5) & 0xFFFF


def _is_prologue(word: int) -> bool:
    """str xN, [sp, #-imm]!  or  stp xN, xM, [sp, #-imm]!"""
    if word & 0xFFE00C00 == 0xF8000C00 and (word >> 5) & 0x1F == 31:
        return True
    return word & 0xFFC00000 == 0xA9800000 and (word >> 5) & 0x1F == 31


# --------------------------------------------------------------------------- #
# site discovery
# --------------------------------------------------------------------------- #

def find_resume_site(text: Text):
    """Address of the ``b.ne`` that guards the impossible upshift(READY)."""
    hits = []
    for base, offset, size in text.ranges:
        for pos in range(offset, offset + size - 4 * 8, 4):
            vaddr = base + (pos - offset)
            word = struct.unpack_from("<I", text.data, pos)[0]
            cmp1 = _cmp_imm(word)
            if not cmp1 or cmp1[1] != 1:              # cmp wN, #1
                continue
            br1 = _cond_branch(struct.unpack_from("<I", text.data, pos + 4)[0])
            if not br1 or br1[0] != 0:                # b.eq
                continue
            for step in range(2, 8):
                off2 = pos + 4 * step
                word2 = struct.unpack_from("<I", text.data, off2)[0]
                cmp2 = _cmp_imm(word2)
                if not cmp2 or cmp2[1] != 6 or cmp2[0] != cmp1[0]:
                    continue
                br2 = _cond_branch(struct.unpack_from("<I", text.data, off2 + 4)[0])
                if br2 and br2[0] == 1:              # b.ne
                    hits.append(vaddr + 4 * (step + 1))
                break
    return hits


def function_start(text: Text, site: int) -> int:
    """Nearest prologue at or before the site (functions have one each)."""
    vaddr = site
    while vaddr > 0:
        word = text.read(vaddr)
        if word is None:
            return 0
        if _is_prologue(word):
            return vaddr
        vaddr -= 4
    return 0


def function_end(text: Text, start: int, limit: int = 0x4000) -> int:
    """First prologue after the start (exclusive), bounded."""
    vaddr = start + 4
    while vaddr < start + limit:
        word = text.read(vaddr)
        if word is None:
            break
        if _is_prologue(word):
            return vaddr
        vaddr += 4
    return start + limit


def _is_control_flow(word: int) -> bool:
    if word & 0xFC000000 in (0x14000000, 0x94000000):     # b / bl
        return True
    if word & 0xFF000010 == 0x54000000:                   # b.cond
        return True
    if word & 0xFFFFFC1F in (0xD61F0000, 0xD63F0000):     # br / blr
        return True
    return word == arm64.RET


def common_exit(text: Text, start: int, end: int):
    """The function's epilogue label: the first instruction of the return block.

    Walking back from the final ``ret`` over straight-line code stops at the
    first call or branch; that address is where every exit path jumps to
    (``ldr w8,[x22]; cmp; csel w0,..; ldp..; ret``).
    """
    vaddr = start
    last_ret = None
    targets = set()
    while vaddr < end:
        word = text.read(vaddr)
        if word is None:
            break
        if word == arm64.RET:
            last_ret = vaddr
        target = _branch_target(word, vaddr)
        if target and start <= target < end:
            targets.add(target)
        vaddr += 4
    if last_ret is None:
        return None
    cursor = last_ret - 4
    while cursor > start:
        word = text.read(cursor)
        if word is None or _is_control_flow(word):
            break
        cursor -= 4
    candidate = cursor + 4
    if candidate in targets or not targets:
        return candidate
    near = [t for t in targets if last_ret - 0x40 <= t < last_ret]
    return min(near) if near else candidate


def find_cave(text: Text, size: int = CAVE_SIZE):
    """A run of zero bytes inside an executable section."""
    for base, offset, span in text.ranges:
        pos = 0
        while pos + size <= span:
            chunk = text.data[offset + pos:offset + pos + size]
            if chunk.count(0) == size:
                return base + pos
            pos += 4
    return None


def find_state_offset(text: Text, start: int, end: int):
    """The session struct offset the function uses (0x4040 here)."""
    vaddr = start
    while vaddr < end:
        word = text.read(vaddr)
        if word is None:
            break
        mov = _movz(word)
        if mov and mov[1] == FLAG_BASE_IMM:
            nxt = text.read(vaddr + 4)
            if nxt is not None and nxt & 0xFFC00000 == 0x8B000000:   # add xN, xM, xI
                return mov[1]
        vaddr += 4
    return None


# --------------------------------------------------------------------------- #
# public entry point
# --------------------------------------------------------------------------- #

def patch(lib: bytes, verbose: bool = True):
    """Return (patched bytes, report) for libpxrruntime.so."""
    elf = ELF(lib)
    text = Text(elf)
    report = {"rules": [], "applied": 0}

    def note(rule, target, detail):
        report["rules"].append({"rule": rule, "target": target or "-", "detail": detail})
        if verbose:
            print("  [%s] %-22s %s" % (rule, target or "-", detail))

    sites = find_resume_site(text)
    if len(sites) != 1:
        note("R", "-", "session state machine not found (%d hits, skipped)" % len(sites))
        return lib, report
    site = sites[0]
    start = function_start(text, site)
    end = function_end(text, start)
    already = _cond_branch(text.read(site))
    if already and not (start <= site + already[1] < end):
        note("R", "-", "already patched (branch at %#x leaves the function)" % site)
        return lib, report
    end = function_end(text, start)
    exit_addr = common_exit(text, start, end)
    cave = find_cave(text)
    base_imm = find_state_offset(text, start, end)
    note("R", "site", "%#x (function %#x..%#x)" % (site, start, end))
    if not (start and exit_addr and cave and base_imm):
        note("R", "-", "cannot build the cave (start=%s exit=%s cave=%s off=%s)"
             % (start, exit_addr, cave, base_imm))
        return lib, report

    buf = bytearray(lib)
    flag = base_imm + FLAG_DELTA
    code = [
        0xD2880901 | ((flag & 0xFFFF) << 5),           # movz x1, #flag
        0x8B010261,                                    # add  x1, x19, x1
        0x52800029,                                    # mov  w9, #1
        0x39000029,                                    # strb w9, [x1]
        0x52800122,                                    # mov  w2, #9   (STOPPING)
        0xAA1403E0,                                    # mov  x0, x20
        0xAA1303E1,                                    # mov  x1, x19
        arm64.bl(cave + 0x1C, start),                  # bl   manage_state
        arm64.b(cave + 0x20, exit_addr),               # b    epilogue
    ]
    if any(buf[elf.vaddr_to_offset(cave):elf.vaddr_to_offset(cave) + CAVE_SIZE]):
        note("R", "-", "code cave at %#x is not empty (skipped)" % cave)
        return lib, report
    text.write(buf, site, arm64.b_cond(site, cave, 1))   # b.ne cave
    for index, word in enumerate(code):
        text.write(buf, cave + 4 * index, word)
    report["applied"] = 2
    note("R", "cave", "%#x: flag %#x, action 9, manage_state %#x, exit %#x"
         % (cave, flag, start, exit_addr))
    return bytes(buf), report

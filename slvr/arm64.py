"""AArch64 helpers: encode the few instructions we need and match others.

The patchers never assume fixed addresses.  They scan a function body for an
instruction shape (with masks, so registers do not matter) and rewrite it.
"""

from __future__ import annotations

NOP = 0xD503201F
RET = 0xD65F03C0


# --------------------------------------------------------------------------- #
# encoders
# --------------------------------------------------------------------------- #

def movz(rd: int, imm: int, width: int = 32) -> int:
    """movz w<rd>, #imm  /  movz x<rd>, #imm  (imm must fit in 16 bits)."""
    if not 0 <= imm <= 0xFFFF:
        raise ValueError("immediate %d does not fit in movz" % imm)
    sf = 1 if width == 64 else 0
    return (sf << 31) | 0x52800000 | (imm << 5) | rd


def b(pc: int, target: int) -> int:
    delta = target - pc
    if delta % 4 or not -(1 << 27) <= delta < (1 << 27):
        raise ValueError("branch from %#x to %#x is out of range" % (pc, target))
    return 0x14000000 | ((delta >> 2) & 0x3FFFFFF)


def bl(pc: int, target: int) -> int:
    delta = target - pc
    if delta % 4 or not -(1 << 27) <= delta < (1 << 27):
        raise ValueError("call from %#x to %#x is out of range" % (pc, target))
    return 0x94000000 | ((delta >> 2) & 0x3FFFFFF)


def b_cond(pc: int, target: int, cond: int) -> int:
    delta = target - pc
    if delta % 4 or not -(1 << 20) <= delta < (1 << 20):
        raise ValueError("conditional branch out of range")
    return 0x54000000 | (((delta >> 2) & 0x7FFFF) << 5) | cond


# --------------------------------------------------------------------------- #
# decoders (return None when the word is not that instruction)
# --------------------------------------------------------------------------- #

def ldrh_imm(word: int):
    """ldrh w<rt>, [x<rn>, #imm]  ->  (rt, rn, imm) or None."""
    if word & 0xFFC00000 != 0x79400000:
        return None
    return word & 0x1F, (word >> 5) & 0x1F, ((word >> 10) & 0xFFF) * 2


def ldr_x_imm(word: int):
    """ldr x<rt>, [x<rn>, #imm]  ->  (rt, rn, imm) or None."""
    if word & 0xFFC00000 != 0xF9400000:
        return None
    return word & 0x1F, (word >> 5) & 0x1F, ((word >> 10) & 0xFFF) * 8


def str_x_post(word: int):
    """str x<rt>, [x<rn], #imm  ->  (rt, rn, imm) or None."""
    if word & 0xFFE00C00 != 0xF8000400:
        return None
    imm = (word >> 12) & 0x1FF              # byte offset, signed 9 bit
    if imm & 0x100:
        imm -= 0x200
    return word & 0x1F, (word >> 5) & 0x1F, imm


def csinc_32(word: int):
    """csinc w<rd>, w<rn>, w<rm>, <cond>  ->  (rd, rn, rm, cond) or None."""
    if word & 0xFFE00C00 != 0x1A800400:
        return None
    return word & 0x1F, (word >> 5) & 0x1F, (word >> 16) & 0x1F, (word >> 12) & 0xF


def movz_imm(word: int):
    """movz (32/64) -> (rd, imm, sf) or None."""
    if word & 0x7F800000 != 0x52800000:
        return None
    return word & 0x1F, (word >> 5) & 0xFFFF, (word >> 31) & 1


def fcmp_reg(word: int):
    """fcmp s<n>, s<m> -> (rn, rm) or None."""
    if word & 0xFFE0FC1F != 0x1E202000:
        return None
    return (word >> 5) & 0x1F, (word >> 16) & 0x1F


def bl_target(word: int, pc: int):
    """Address of a direct call, or None."""
    if word & 0xFC000000 != 0x94000000:
        return None
    delta = (word & 0x3FFFFFF) << 2
    if delta & 0x8000000:
        delta -= 0x10000000
    return pc + delta


def b_target(word: int, pc: int):
    """Address of a direct unconditional branch, or None."""
    if word & 0xFC000000 != 0x14000000:
        return None
    delta = (word & 0x3FFFFFF) << 2
    if delta & 0x8000000:
        delta -= 0x10000000
    return pc + delta


# --------------------------------------------------------------------------- #
# scanning
# --------------------------------------------------------------------------- #

def scan(words, start: int = 0, end: int = None):
    """Yield (index, word) over a word list."""
    end = len(words) if end is None else end
    for i in range(start, end):
        yield i, words[i]


def find_all(words, predicate, start: int = 0, end: int = None):
    """[(index, value)] for every word accepted by *predicate*."""
    end = len(words) if end is None else end
    out = []
    for i in range(start, end):
        value = predicate(words[i])
        if value is not None:
            out.append((i, value))
    return out

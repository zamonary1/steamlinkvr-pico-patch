"""Minimal readers for the two binary formats we patch.

Both readers are deliberately tiny: we only need symbol lookup for ARM64
shared objects and enough of the DEX index tables to find one method body.
Everything is read-only; the patchers take plain ``bytes`` and return new ones.
"""

from __future__ import annotations

import struct


# --------------------------------------------------------------------------- #
# ELF64 (little endian, shared object)
# --------------------------------------------------------------------------- #

class ELF:
    """Just enough ELF64 to walk sections, segments and the symbol tables."""

    def __init__(self, data: bytes):
        if data[:4] != b"\x7fELF":
            raise ValueError("not an ELF file")
        if data[4] != 2 or data[5] != 1:
            raise ValueError("only little-endian ELF64 is supported")
        self.data = data
        self.e_shoff = struct.unpack_from("<Q", data, 0x28)[0]
        self.e_shentsize = struct.unpack_from("<H", data, 0x3A)[0]
        self.e_shnum = struct.unpack_from("<H", data, 0x3C)[0]
        self.e_shstrndx = struct.unpack_from("<H", data, 0x3E)[0]

        self.sections = []
        for i in range(self.e_shnum):
            off = self.e_shoff + i * self.e_shentsize
            (name, stype, flags, addr, offset, size,
             link, info, align, entsize) = struct.unpack_from("<IIQQQQIIQQ", data, off)
            self.sections.append({
                "name_off": name, "type": stype, "flags": flags, "addr": addr,
                "offset": offset, "size": size, "link": link, "info": info,
                "entsize": entsize,
            })
        strtab = self.sections[self.e_shstrndx]
        shstr = data[strtab["offset"]:strtab["offset"] + strtab["size"]]
        for sec in self.sections:
            sec["name"] = _cstr(shstr, sec["name_off"])

    # -- segments ----------------------------------------------------------
    def load_segments(self):
        """[(vaddr, offset, filesz, flags)] from the program headers."""
        e_phoff = struct.unpack_from("<Q", self.data, 0x20)[0]
        e_phentsize = struct.unpack_from("<H", self.data, 0x36)[0]
        e_phnum = struct.unpack_from("<H", self.data, 0x38)[0]
        out = []
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            p_type, p_flags, p_offset, p_vaddr, _paddr, p_filesz, _memsz, _align = \
                struct.unpack_from("<IIQQQQQQ", self.data, off)
            if p_type == 1:                      # PT_LOAD
                out.append((p_vaddr, p_offset, p_filesz, p_flags))
        return out

    def vaddr_to_offset(self, vaddr: int) -> int:
        for va, off, filesz, _flags in self.load_segments():
            if va <= vaddr < va + filesz:
                return off + (vaddr - va)
        raise ValueError("address %#x is not in a loadable segment" % vaddr)

    def offset_to_vaddr(self, offset: int) -> int:
        for va, off, filesz, _flags in self.load_segments():
            if off <= offset < off + filesz:
                return va + (offset - off)
        raise ValueError("offset %#x is not in a loadable segment" % offset)

    def text_ranges(self):
        """[(vaddr, offset, size)] for executable sections."""
        for sec in self.sections:
            if sec["flags"] & 0x4 and sec["size"]:      # SHF_EXECINSTR
                yield sec["addr"], sec["offset"], sec["size"]

    # -- symbols -----------------------------------------------------------
    def symbols(self):
        """Yield (name, address, size, is_function) from every symbol table."""
        for sec in self.sections:
            if sec["type"] not in (2, 11):       # SHT_SYMTAB / SHT_DYNSYM
                continue
            if not sec["entsize"]:
                continue
            strtab = self.sections[sec["link"]]
            strs = self.data[strtab["offset"]:strtab["offset"] + strtab["size"]]
            for i in range(sec["size"] // sec["entsize"]):
                off = sec["offset"] + i * sec["entsize"]
                st_name, st_info, _other, _shndx, st_value, st_size = \
                    struct.unpack_from("<IBBHQQ", self.data, off)
                if st_value == 0:
                    continue
                yield (_cstr(strs, st_name), st_value, st_size,
                       (st_info & 0xF) == 2)

    def function_by_name(self, needle: str):
        """(name, address, size) of the first function whose name has *needle*."""
        best = None
        for name, addr, size, func in self.symbols():
            if not func or needle not in name:
                continue
            if best is None or size > best[2]:      # prefer the real definition
                best = (name, addr, size)
        return best


# --------------------------------------------------------------------------- #
# DEX (only the index tables and code items)
# --------------------------------------------------------------------------- #

class Dex:
    """Reads the DEX tables needed to find and edit instruction literals."""

    def __init__(self, data: bytes):
        if data[:4] != b"dex\n":
            raise ValueError("not a DEX file")
        self.data = data
        self.string_ids_size, self.string_ids_off = struct.unpack_from("<II", data, 0x38)
        self.type_ids_size, self.type_ids_off = struct.unpack_from("<II", data, 0x40)
        self.method_ids_size, self.method_ids_off = struct.unpack_from("<II", data, 0x58)
        self.class_defs_size, self.class_defs_off = struct.unpack_from("<II", data, 0x60)
        self._strings = {}
        self._types = {}

    # -- primitive tables ---------------------------------------------------
    def string(self, idx: int) -> str:
        cached = self._strings.get(idx)
        if cached is not None:
            return cached
        off = struct.unpack_from("<I", self.data, self.string_ids_off + idx * 4)[0]
        start = _uleb_end(self.data, off)             # skip uleb128 utf16 length
        end = self.data.find(b"\0", start)
        val = self.data[start:end].decode("utf-8", "replace")
        self._strings[idx] = val
        return val

    def type_name(self, idx: int) -> str:
        cached = self._types.get(idx)
        if cached is not None:
            return cached
        sidx = struct.unpack_from("<I", self.data, self.type_ids_off + idx * 4)[0]
        name = self.string(sidx)
        self._types[idx] = name
        return name

    def method(self, idx: int):
        """(class_descriptor, name) for a method index."""
        off = self.method_ids_off + idx * 8
        class_idx, _proto_idx, name_idx = struct.unpack_from("<HHI", self.data, off)
        return self.type_name(class_idx), self.string(name_idx)

    # -- classes / methods ---------------------------------------------------
    def classes(self):
        """Yield (descriptor, class_data_off) for every class definition."""
        for i in range(self.class_defs_size):
            off = self.class_defs_off + i * 32
            class_idx = struct.unpack_from("<I", self.data, off)[0]
            class_data_off = struct.unpack_from("<I", self.data, off + 24)[0]
            yield self.type_name(class_idx), class_data_off

    def methods_with_code(self, class_data_off: int):
        """Yield (method_idx, code_off) for one class_data_item."""
        if not class_data_off:
            return
        pos = class_data_off
        static_n, pos = _uleb(self.data, pos)
        instance_n, pos = _uleb(self.data, pos)
        direct_n, pos = _uleb(self.data, pos)
        virtual_n, pos = _uleb(self.data, pos)
        for _ in range(static_n + instance_n):        # skip fields
            _v, pos = _uleb(self.data, pos)
            _acc, pos = _uleb(self.data, pos)
        for count in (direct_n, virtual_n):
            idx = 0
            for _ in range(count):
                diff, pos = _uleb(self.data, pos)
                idx += diff
                _acc, pos = _uleb(self.data, pos)
                code_off, pos = _uleb(self.data, pos)
                if code_off:
                    yield idx, code_off

    def code_insns(self, code_off: int):
        """(insns_offset, [u16 words]) for a code_item."""
        (_regs, _ins, _outs, _tries, _dbg,
         insns_size) = struct.unpack_from("<HHHHII", self.data, code_off)
        start = code_off + 16
        words = list(struct.unpack_from("<%dH" % insns_size, self.data, start))
        return start, words


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _cstr(blob: bytes, off: int) -> str:
    end = blob.find(b"\0", off)
    return blob[off:end].decode("latin1") if end >= 0 else ""


def _uleb(blob: bytes, pos: int):
    result = 0
    shift = 0
    while True:
        byte = blob[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _uleb_end(blob: bytes, pos: int) -> int:
    while blob[pos] & 0x80:
        pos += 1
    return pos + 1

#!/usr/bin/env python3
"""Compare two APKs member by member and print where the bytes differ.

    python3 tools/compare.py working.apk stock.apk
    python3 tools/compare.py working.apk stock.apk --bytes    # byte ranges too

Used to keep track of "what exactly did the patch change": the patcher is only
trusted because its output can be diffed against a build that is known to run.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import zipfile


def members(path: str):
    with zipfile.ZipFile(path) as z:
        return {i.filename: z.read(i.filename) for i in z.infolist()}


def ranges(a: bytes, b: bytes, limit: int = 12):
    """[(start, end)] of differing byte runs (end exclusive)."""
    out = []
    start = None
    for i in range(min(len(a), len(b))):
        if a[i] != b[i]:
            if start is None:
                start = i
        elif start is not None:
            out.append((start, i))
            start = None
            if len(out) >= limit:
                return out
    if start is not None:
        out.append((start, min(len(a), len(b))))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="diff two APKs")
    ap.add_argument("left", help="reference APK (e.g. the one that works)")
    ap.add_argument("right", help="APK to compare (e.g. the stock one)")
    ap.add_argument("--bytes", action="store_true", help="show differing byte ranges")
    ap.add_argument("--sig", action="store_true", help="include META-INF/ (signature files)")
    args = ap.parse_args()

    left, right = members(args.left), members(args.right)
    print("left : %s (%d members)" % (args.left, len(left)))
    print("right: %s (%d members)" % (args.right, len(right)))

    def visible(name):
        return args.sig or not name.startswith("META-INF/")

    only_left = sorted(n for n in set(left) - set(right) if visible(n))
    only_right = sorted(n for n in set(right) - set(left) if visible(n))
    common = sorted(n for n in set(left) & set(right) if visible(n))

    if only_left:
        print("\nonly in left (%d):" % len(only_left))
        for name in only_left:
            print("  + %-58s %8d bytes" % (name, len(left[name])))
    if only_right:
        print("\nonly in right (%d):" % len(only_right))
        for name in only_right:
            print("  - %-58s %8d bytes" % (name, len(right[name])))

    differing = []
    for name in common:
        a, b = left[name], right[name]
        if a == b:
            continue
        differing.append((name, a, b))

    print("\nidentical: %d of %d common members" % (len(common) - len(differing), len(common)))
    if not differing:
        print("no differing members -- the APKs carry the same content")
        return 0

    print("\ndiffering members (%d):" % len(differing))
    for name, a, b in differing:
        print("  ~ %-58s %8d vs %8d bytes, sha256 %s / %s"
              % (name, len(a), len(b),
                 hashlib.sha256(a).hexdigest()[:12], hashlib.sha256(b).hexdigest()[:12]))
        if args.bytes:
            for start, end in ranges(a, b):
                left_hex = a[start:end].hex()
                right_hex = b[start:end].hex()
                if len(left_hex) > 40:
                    left_hex, right_hex = left_hex[:40] + "..", right_hex[:40] + ".."
                print("      %#08x..%#08x  left %s  right %s" % (start, end, left_hex, right_hex))
    return 0


if __name__ == "__main__":
    sys.exit(main())

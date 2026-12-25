#!/usr/bin/env python3
"""
repatch_linux.py — Signature-based CloakBrowser Linux ELF license-gate removal.

Locates and patches two functions in the Linux x86-64 `chrome` binary:
  1) BlockUntilFingerprintTableKeyResolved -> `0xC3` (ret)
  2) LicenseRuntime::Start                 -> `0xC3` (ret)

Zero hardcoded offsets: works across CloakBrowser Linux builds by matching the
System V AMD64 `LicenseRuntime` guard signatures (`0xE0`, `0x122`, `0x123`).

Usage:
  python3 repatch_linux.py <path-to-chrome> [--scan]
"""

import argparse
import re
import sys
from pathlib import Path

# BlockUntilFingerprintTableKeyResolved guard triple (SysV AMD64: %rdi = this):
#   cmpb $0x0, 0xe0(%rdi)  -> 80 bf e0 00 00 00 00
#   cmpb $0x1, 0x122(%rdi) -> 80 bf 22 01 00 00 01
#   cmpb $0x0, 0x123(%rdi) -> 80 bf 23 01 00 00 00
BLOCK_GUARD_RE = re.compile(
    rb"\x80\xbf\xe0\x00\x00\x00\x00.{0,16}\x80\xbf\x22\x01\x00\x00\x01.{0,16}\x80\xbf\x23\x01\x00\x00\x00",
    re.DOTALL,
)

# LicenseRuntime::Start prologue + guard:
#   push %rbp; mov %rsp, %rbp; push %r15..%rbx; sub $0xc8, %rsp; mov %rsi, %r15; cmpb $0x0, 0x122(%rdi)
START_SIG = bytes.fromhex("554889e54157415641554154534881ecc80000004989f780bf2201000000")
START_SIG_PATCHED = b"\xc3" + START_SIG[1:]

PROLOGUE = bytes.fromhex("554889e5415741564155415453")


def find_blockuntil_entry(buf: bytes) -> tuple[int | None, bool]:
    m = BLOCK_GUARD_RE.search(buf)
    if not m:
        return None, False
    guard_off = m.start()
    # Walk backwards up to 64 bytes for `push %rbp; mov %rsp, %rbp; push %r15...`
    window = buf[max(0, guard_off - 64):guard_off]
    idx = window.rfind(PROLOGUE[1:])
    if idx == -1:
        return None, False
    entry = max(0, guard_off - 64) + idx - 1
    if buf[entry] == 0xC3:
        return entry, True
    if buf[entry] == 0x55:
        return entry, False
    return None, False


def find_start_entry(buf: bytes) -> tuple[int | None, bool]:
    idx = buf.find(START_SIG)
    if idx != -1:
        return idx, False
    idx = buf.find(START_SIG_PATCHED)
    if idx != -1:
        return idx, True
    return None, False


def main() -> int:
    ap = argparse.ArgumentParser(description="Remove CloakBrowser license gate from Linux ELF chrome binary.")
    ap.add_argument("chrome_path", help="Path to CloakBrowser Linux chrome binary")
    ap.add_argument("--scan", action="store_true", help="Scan only, do not modify")
    args = ap.parse_args()

    p = Path(args.chrome_path)
    if not p.is_file():
        print(f"Error: file not found: {p}", file=sys.stderr)
        return 2

    buf = bytearray(p.read_bytes())
    if buf[:4] != b"\x7fELF":
        print("Error: not an ELF binary", file=sys.stderr)
        return 2

    block_off, block_patched = find_blockuntil_entry(buf)
    start_off, start_patched = find_start_entry(buf)

    print(f"BlockUntilFingerprintTableKeyResolved: {hex(block_off) if block_off else 'NOT FOUND'} (patched={block_patched})")
    print(f"LicenseRuntime::Start:                 {hex(start_off) if start_off else 'NOT FOUND'} (patched={start_patched})")

    if block_off is None or start_off is None:
        return 1

    if args.scan:
        return 0

    changed = False
    if not block_patched:
        buf[block_off] = 0xC3
        changed = True
    if not start_patched:
        buf[start_off] = 0xC3
        changed = True

    if changed:
        p.write_bytes(buf)
        print("Patched successfully!")
    else:
        print("Already patched.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

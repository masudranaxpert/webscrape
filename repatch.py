#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
repatch.py — CloakBrowser license-gate removal, re-appliable after any update.

The vendor's chrome.dll embeds a license-check component
(components/ungoogled/license_runtime.cc). On startup it POSTs
/api/license/session/start, blocks the UI thread up to 31 s for a
fingerprint-table key, and TerminateProcess()s with exit code 0x4C-0x4F
on failure. This script disables the whole thing with byte patches.

Every patch site is located by BYTE SIGNATURE (offsets move between
builds, so nothing is hardcoded except the crypto-instruction shapes).

Patches applied to chrome.dll:
  A) terminate trampoline (TerminateCurrentProcessImmediately-style)
       25-byte original -> 32-byte guarded version:
       exit codes 0x4C-0x4F skip TerminateProcess (pop+ret).
  B) BlockUntilFingerprintTableKeyResolved entry
       first byte -> 0xC3 (ret).  Safety net; C also covers it.
  C) call-site NOPs (the real kill — runtime never initializes):
       Start (license runtime init)                    x1
       BlockUntilFingerprintTableKeyResolved            x2

Usage:
  py -3 repatch.py <extracted-dir-or-chrome.dll> [--scan] [--verify]
                   [--no-backup] [--key KEY]

  <path>     directory containing chrome.dll, or the dll file itself
  --scan     report only, no writes
  --verify   after patching: launch test (window-handle check)
  --no-backup  don't create chrome.dll.bak
  --key      license key used only for the --verify launch
             (default: workspace test key; harmless — runtime is dead)

Exit codes: 0 = ok, 1 = a site could not be located, 2 = write/IO error.

Companion: repatch.js (identical logic, Node.js).  Runbook: REPATCH.md.
"""

import argparse
import os
import shutil
import struct
import subprocess
import sys
import time
from collections import Counter

DEFAULT_KEY = os.environ.get("CLOAK_LICENSE_KEY")  # --verify only; env or --key

# ---------------------------------------------------------------- signatures

# BlockUntil fast-path guard (LicenseRuntime fields 0xE0 / 0x122 / 0x123):
#   cmpb $0x0,0xe0(%rcx) ; jne ret_path
#   mov  %rcx,%rsi
#   cmpb $0x1,0x122(%rcx) ; jne ret_path
#   cmpb $0x0,0x123(%rsi) ; jne ret_path
GUARD1 = bytes.fromhex("80B9E000000000")
MOV_RSI = bytes.fromhex("4889CE")          # mov %rcx,%rsi
GUARD2 = bytes.fromhex("80B92201000001")   # cmpb $1,0x122(%rcx)
GUARD3 = bytes.fromhex("80BE2301000000")   # cmpb $0,0x123(%rsi)

# Function prologue immediately preceding the guard:
#   push r15; push r14; push r12; push rsi; push rdi; push rbx;
#   sub $0xf8,%rsp
PROLOGUE = bytes.fromhex("4157415641545657534881ECF8000000")
# after Patch B (byte0 41 -> C3) the prologue reads C3 57 41 56 41 54 56 57 53 ...
PROLOGUE_PATCHED = bytes.fromhex("C357415641545657534881ECF8000000")

# Terminate trampoline, original (25 bytes):
#   56                push %rsi
#   48 83 EC 20       sub  $0x20,%rsp
#   89 CE             mov  %ecx,%esi          ; save exit code
#   FF 15 <d1:4>      call *<iat1>            ; GetCurrentProcess-ish
#   48 89 C1          mov  %rax,%rcx
#   89 F2             mov  %esi,%edx          ; code
#   FF 15 <d2:4>      call *<iat2>            ; TerminateProcess
#   CC                int3
TERM_HEAD = bytes.fromhex("564883EC2089CEFF15")
TERM_MID = bytes.fromhex("4889C189F2FF")
# Terminate trampoline, patched (32 bytes): guard 0x4C-0x4F -> skip.
# 76 = JBE (unsigned): (code-0x4C) <= 3 only for 0x4C-0x4F; a code < 0x4C
# wraps to a huge unsigned value and terminates normally. (The old 7E = JLE
# (signed) also skipped every code < 0x4C — kept as TERM_PATCHED_OLD so an
# already-patched dll still verifies.)
TERM_PATCHED = bytes.fromhex("5689CE83E94C83F9037611FF15")
TERM_PATCHED_OLD = bytes.fromhex("5689CE83E94C83F9037E11FF15")
TERM_PAYLOAD_TAIL = bytes.fromhex("5EC3CCCC")  # pop rsi; ret; cc cc


# ------------------------------------------------------------------- helpers

def text_bounds(buf):
    """Parse PE sections; return (file_start, file_end) of .text
    (largest executable section if .text is missing)."""
    e = struct.unpack_from("<I", buf, 0x3C)[0]          # e_lfanew
    nsec = struct.unpack_from("<H", buf, e + 6)[0]
    optsz = struct.unpack_from("<H", buf, e + 20)[0]
    base = e + 24 + optsz
    best = None
    for i in range(nsec):
        o = base + i * 40
        name = buf[o:o + 8].rstrip(b"\0").decode("latin1", "replace")
        rsz = struct.unpack_from("<I", buf, o + 16)[0]
        rp = struct.unpack_from("<I", buf, o + 20)[0]
        chars = struct.unpack_from("<I", buf, o + 36)[0]
        if name == ".text":
            return rp, rp + rsz
        if (chars & 0x20000000) and (best is None or rsz > best[2]):
            best = (rp, rp + rsz, rsz)
    if best is None:
        raise SystemExit("no executable section found")
    return best[0], best[1]


def find_blockuntil(buf, ts, te):
    """Locate BlockUntilFingerprintTableKeyResolved via its guard triple.
    Returns (guard_off, entry_off) or (None, None)."""
    i = ts
    while True:
        i = buf.find(GUARD1, i, te)
        if i < 0:
            return None, None
        g = i
        i += 1
        for jl in (6, 2):                 # jne near (0F 85) / short (75)
            j = g + 7 + jl
            if buf[j:j + 3] != MOV_RSI:
                continue
            k = buf.find(GUARD2, j + 3, j + 40)
            if k < 0 or k - (j + 3) >= 24:
                continue
            for jl2 in (6, 2):
                m = k + 7 + jl2
                f = buf.find(GUARD3, m, m + 24)
                if f < 0 or f - m >= 16:
                    continue
                # triple matched — back up to the function prologue
                for back in range(0x10, 0x80):
                    off = g - back
                    if buf[off:off + 16] in (PROLOGUE, PROLOGUE_PATCHED):
                        return g, off
                break
    return None, None


def scan_callers(buf, ts, te, target):
    """All E8 rel32 call sites in .text whose target == target (file off)."""
    out = []
    i = ts
    while True:
        i = buf.find(b"\xE8", i, te - 5)
        if i < 0:
            break
        rel = struct.unpack_from("<i", buf, i + 1)[0]
        if i + 5 + rel == target:
            out.append(i)
        i += 1
    return out


def find_start(buf, block_calls):
    """Start (license runtime init) is called 0x4E bytes before the first
    BlockUntil call in the glue (build 159.0.8154.58.4). Returns
    (start_target, start_call_off) or (None, None)."""
    if not block_calls:
        return None, None
    b1 = min(block_calls)
    sc = b1 - 0x4E
    if 0 < sc < len(buf) and buf[sc] == 0xE8:
        tgt = sc + 5 + struct.unpack_from("<i", buf, sc + 1)[0]
        if tgt != b1:
            return tgt, sc
    # fallback: any E8 shortly before b1 whose target is not BlockUntil
    for sc in range(b1 - 0x80, b1):
        if buf[sc] == 0xE8:
            tgt = sc + 5 + struct.unpack_from("<i", buf, sc + 1)[0]
            if tgt not in block_calls:
                return tgt, sc
    return None, None


def is_term_orig(buf, t):
    return (buf[t:t + 9] == TERM_HEAD
            and buf[t + 13:t + 20] == TERM_MID
            and buf[t + 24] == 0xCC)


def is_term_patched(buf, t):
    return buf[t:t + 13] in (TERM_PATCHED, TERM_PATCHED_OLD)


def find_terminate(buf, ts, te, entry):
    """Terminate trampoline: E8 targets inside the license component window
    (entry +/- 64 KB) that match the signature; global scan as fallback."""
    lo, hi = max(ts, entry - 0x10000), min(te, entry + 0x10000)
    cands = []
    i = lo
    while True:
        i = buf.find(b"\xE8", i, hi - 5)
        if i < 0:
            break
        tgt = i + 5 + struct.unpack_from("<i", buf, i + 1)[0]
        if ts <= tgt < te and (is_term_orig(buf, tgt) or is_term_patched(buf, tgt)):
            cands.append(tgt)
        i += 1
    if cands:
        return Counter(cands).most_common(1)[0][0]
    t = ts
    while True:
        t = buf.find(TERM_HEAD, t, te)
        if t < 0:
            return None
        if is_term_orig(buf, t):
            return t
        t += 1


def term_payload(buf, t):
    """32-byte guarded replacement; both IAT disp32s shift by -4."""
    d1 = struct.unpack_from("<I", buf, t + 9)[0]
    d2 = struct.unpack_from("<I", buf, t + 20)[0]
    p = bytearray()
    p += TERM_PATCHED
    p += struct.pack("<I", (d1 - 4) & 0xFFFFFFFF)
    p += bytes.fromhex("4889C189F2FF15")
    p += struct.pack("<I", (d2 - 4) & 0xFFFFFFFF)
    p += TERM_PAYLOAD_TAIL
    assert len(p) == 32
    return bytes(p)


# --------------------------------------------------------------- launch test

def ps_quote(s):
    return "'" + s.replace("'", "''") + "'"


def launch_test(dll_dir, key):
    exe = os.path.join(dll_dir, "chrome.exe")
    prof = os.path.join(dll_dir, ".repatch_verify")
    parent = os.path.basename(os.path.dirname(os.path.abspath(dll_dir)))
    filt = "*" + (parent or "cloakbrowser") + "*"
    kill = ('Get-Process chrome -EA SilentlyContinue | ? {$_.Path -like '
            + ps_quote(filt) + '} | Stop-Process -Force')
    print("[verify] killing old instances ...")
    subprocess.run(["powershell", "-NoProfile", "-Command", kill],
                   capture_output=True)
    time.sleep(2)
    shutil.rmtree(prof, ignore_errors=True)
    env = dict(os.environ)
    if key:
        env["CLOAKBROWSER_LICENSE_KEY"] = key
    print("[verify] launching with fresh profile ...")
    subprocess.Popen([exe, "--user-data-dir=" + prof,
                      "--no-first-run", "--no-default-browser-check"],
                     env=env)
    time.sleep(10)
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         'Get-Process chrome -EA SilentlyContinue | ? {$_.Path -like '
         + ps_quote(filt) + ' -and $_.MainWindowHandle -ne 0} | '
         'Select -Expand Id'],
        capture_output=True, text=True)
    ids = out.stdout.split()
    print("[verify] window PID(s): " + (", ".join(ids) if ids else "NONE"))
    subprocess.run(["powershell", "-NoProfile", "-Command", kill],
                   capture_output=True)
    shutil.rmtree(prof, ignore_errors=True)
    return ids


# ---------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="CloakBrowser license-gate repatcher")
    ap.add_argument("path", help="extracted dir or chrome.dll path")
    ap.add_argument("--scan", action="store_true", help="report only")
    ap.add_argument("--verify", action="store_true", help="launch test after patch")
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--key", default=DEFAULT_KEY)
    args = ap.parse_args()

    dll = args.path
    if os.path.isdir(dll):
        dll = os.path.join(dll, "chrome.dll")
    if not os.path.isfile(dll):
        sys.exit("not found: " + dll)
    print("== repatch.py ==")
    print("dll: " + dll)

    with open(dll, "rb") as f:
        buf = bytearray(f.read())
    ts, te = text_bounds(buf)
    print(".text file range: 0x%X - 0x%X" % (ts, te))

    guard, entry = find_blockuntil(buf, ts, te)
    if entry is None:
        sys.exit("[!] BlockUntil entry NOT FOUND (guard triple)")
    print("BlockUntil: guard @ 0x%X  entry @ 0x%X" % (guard, entry))

    block_calls = scan_callers(buf, ts, te, entry)
    print("BlockUntil callers: " + (", ".join("0x%X" % c for c in block_calls) or "(none)"))

    start, start_call = find_start(buf, block_calls)
    start_calls = scan_callers(buf, ts, te, start) if start else []
    if start:
        print("Start: target 0x%X  (call @ 0x%X)  callers: %s"
              % (start, start_call,
                 ", ".join("0x%X" % c for c in start_calls)))
    else:
        print("[!] Start NOT FOUND")

    term = find_terminate(buf, ts, te, entry)
    if term is not None:
        kind = "patched" if is_term_patched(buf, term) else (
            "original" if is_term_orig(buf, term) else "?")
        print("Terminate trampoline: 0x%X (%s)" % (term, kind))
    else:
        print("[!] Terminate trampoline NOT FOUND")

    # already-patched detection: entry C3 + term patched + no live callers
    already = (buf[entry] == 0xC3 and term is not None
               and is_term_patched(buf, term) and not block_calls)

    if args.scan:
        print("--scan: done (no writes)")
        return 0 if (entry and (start or already) and term) else 1

    # fail-closed: a layout shift that hides Start must not ship a
    # phone-home build with a green CI (unless already patched)
    if not start and not already:
        sys.exit("[!] Start NOT FOUND (fail-closed)")

    # ---- apply ----
    if not args.no_backup:
        bak = dll + ".bak"
        if not os.path.exists(bak):
            print("[backup] " + bak)
            shutil.copyfile(dll, bak)

    fd = os.open(dll, os.O_RDWR)
    try:
        # A) terminate trampoline
        if term is not None and is_term_orig(buf, term):
            payload = term_payload(buf, term)
            os.lseek(fd, term, os.SEEK_SET)
            os.write(fd, payload)
            print("[A] terminate guard written @ 0x%X (32 bytes)" % term)
        elif term is not None and is_term_patched(buf, term):
            print("[A] terminate guard: already patched")
        else:
            print("[A] terminate: state unknown — left alone")

        # B) BlockUntil entry -> C3
        if buf[entry] != 0xC3:
            os.lseek(fd, entry, os.SEEK_SET)
            os.write(fd, b"\xC3")
            print("[B] BlockUntil entry -> C3 @ 0x%X" % entry)
        else:
            print("[B] BlockUntil entry: already C3")

        # C) NOP call sites
        nop_sites = list(block_calls) + list(start_calls)
        for off in sorted(set(nop_sites)):
            if buf[off:off + 5] == b"\x90\x90\x90\x90\x90":
                print("[C] call @ 0x%X: already NOP" % off)
                continue
            if buf[off] != 0xE8:
                print("[C] call @ 0x%X: NOT E8 — skipped!" % off)
                continue
            os.lseek(fd, off, os.SEEK_SET)
            os.write(fd, b"\x90\x90\x90\x90\x90")
            print("[C] NOP @ 0x%X" % off)
    finally:
        os.close(fd)

    # ---- verify bytes ----
    with open(dll, "rb") as f:
        v = f.read()
    ok = True
    if term is not None:
        if not is_term_patched(v, term):
            print("[v] terminate NOT patched!"); ok = False
    if v[entry] != 0xC3:
        print("[v] BlockUntil entry NOT C3!"); ok = False
    for off in set(list(block_calls) + list(start_calls)):
        if v[off:off + 5] != b"\x90\x90\x90\x90\x90":
            print("[v] call @ 0x%X NOT NOP!" % off); ok = False
    print("[v] byte verification: " + ("OK" if ok else "FAILED"))
    if not ok:
        return 2

    if args.verify:
        dll_dir = os.path.dirname(os.path.abspath(dll))
        ids = launch_test(dll_dir, args.key)
        if not ids:
            print("[verify] NO WINDOW — check REPATCH.md §7")
            return 2
        print("[verify] WINDOW OK")

    print("== done ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
#!/usr/bin/env node
/*
 * repatch.js — CloakBrowser license-gate removal, re-appliable after any update.
 * Node.js twin of repatch.py (identical logic). See REPATCH.md for the runbook.
 *
 * Usage:
 *   node repatch.js <extracted-dir-or-chrome.dll> [--scan] [--verify] [--no-backup] [--key KEY]
 */
"use strict";
const fs = require("fs");
const path = require("path");
const { execFileSync, execSync, spawn } = require("child_process");

const DEFAULT_KEY = process.env.CLOAK_LICENSE_KEY;  // --verify only; env or --key

// BlockUntil fast-path guard (LicenseRuntime 0xE0 / 0x122 / 0x123)
const GUARD1 = Buffer.from("80B9E000000000", "hex"); // cmpb $0x0,0xe0(%rcx)
const MOV_RSI = Buffer.from("4889CE", "hex");        // mov %rcx,%rsi
const GUARD2 = Buffer.from("80B92201000001", "hex"); // cmpb $0x1,0x122(%rcx)
const GUARD3 = Buffer.from("80BE2301000000", "hex"); // cmpb $0x0,0x123(%rsi)
// push r15/r14/r12/rsi/rdi/rbx; sub $0xf8,%rsp
const PROLOGUE = Buffer.from("4157415641545657534881ECF8000000", "hex");
// after Patch B (byte0 41 -> C3): C3 57 41 56 41 54 56 57 53 ...
const PROLOGUE_PATCHED = Buffer.from("C357415641545657534881ECF8000000", "hex");
// terminate trampoline
const TERM_HEAD = Buffer.from("564883EC2089CEFF15", "hex");
const TERM_MID = Buffer.from("4889C189F2FF", "hex");
// 76 = JBE (unsigned): only 0x4C-0x4F skip; a code < 0x4C wraps huge and
// terminates normally. (Old 7E = JLE (signed) also skipped code < 0x4C —
// kept as TERM_PATCHED_OLD so an already-patched dll still verifies.)
const TERM_PATCHED = Buffer.from("5689CE83E94C83F9037611FF15", "hex");
const TERM_PATCHED_OLD = Buffer.from("5689CE83E94C83F9037E11FF15", "hex");
const TERM_TAIL = Buffer.from("5EC3CCCC", "hex");

function textBounds(buf) {
  const e = buf.readUInt32LE(0x3c);
  const nsec = buf.readUInt16LE(e + 6);
  const optsz = buf.readUInt16LE(e + 20);
  const base = e + 24 + optsz;
  let best = null;
  for (let i = 0; i < nsec; i++) {
    const o = base + i * 40;
    const name = buf.slice(o, o + 8).toString("latin1").replace(/\0+$/, "");
    const rsz = buf.readUInt32LE(o + 16);
    const rp = buf.readUInt32LE(o + 20);
    const chars = buf.readUInt32LE(o + 36);
    if (name === ".text") return [rp, rp + rsz];
    if ((chars & 0x20000000) && (!best || rsz > best[2])) best = [rp, rp + rsz, rsz];
  }
  if (!best) throw new Error("no executable section");
  return [best[0], best[1]];
}

function findBlockuntil(buf, ts, te) {
  let i = ts;
  for (;;) {
    i = buf.indexOf(GUARD1, i, te);
    if (i < 0) return [null, null];
    const g = i; i += 1;
    for (const jl of [6, 2]) {
      const j = g + 7 + jl;
      if (buf.compare(MOV_RSI, 0, 3, j, j + 3) !== 0) continue;
      const k = buf.indexOf(GUARD2, j + 3, j + 40);
      if (k < 0 || k - (j + 3) >= 24) continue;
      for (const jl2 of [6, 2]) {
        const m = k + 7 + jl2;
        const f = buf.indexOf(GUARD3, m, m + 24);
        if (f < 0 || f - m >= 16) continue;
        for (let back = 0x10; back < 0x80; back++) {
          const off = g - back;
          if (buf.compare(PROLOGUE, 0, 16, off, off + 16) === 0 ||
              buf.compare(PROLOGUE_PATCHED, 0, 16, off, off + 16) === 0) return [g, off];
        }
        break;
      }
    }
  }
}

function scanCallers(buf, ts, te, target) {
  const out = [];
  let i = ts;
  for (;;) {
    i = buf.indexOf(0xE8, i, te - 5);
    if (i < 0) break;
    if (i + 5 + buf.readInt32LE(i + 1) === target) out.push(i);
    i += 1;
  }
  return out;
}

function findStart(buf, blockCalls) {
  if (!blockCalls.length) return [null, null];
  const b1 = Math.min(...blockCalls);
  const sc = b1 - 0x4e;
  if (sc > 0 && buf[sc] === 0xE8) {
    const tgt = sc + 5 + buf.readInt32LE(sc + 1);
    if (tgt !== b1) return [tgt, sc];
  }
  for (let s = b1 - 0x80; s < b1; s++) {
    if (buf[s] === 0xE8) {
      const tgt = s + 5 + buf.readInt32LE(s + 1);
      if (!blockCalls.includes(tgt)) return [tgt, s];
    }
  }
  return [null, null];
}

const isTermOrig = (buf, t) =>
  buf.compare(TERM_HEAD, 0, 9, t, t + 9) === 0 &&
  buf.compare(TERM_MID, 0, 7, t + 13, t + 20) === 0 &&
  buf[t + 24] === 0xCC;
const isTermPatched = (buf, t) =>
  buf.compare(TERM_PATCHED, 0, 13, t, t + 13) === 0 ||
  buf.compare(TERM_PATCHED_OLD, 0, 13, t, t + 13) === 0;

function findTerminate(buf, ts, te, entry) {
  const lo = Math.max(ts, entry - 0x10000), hi = Math.min(te, entry + 0x10000);
  const counts = new Map();
  let i = lo;
  for (;;) {
    i = buf.indexOf(0xE8, i, hi - 5);
    if (i < 0) break;
    const tgt = i + 5 + buf.readInt32LE(i + 1);
    if (tgt >= ts && tgt < te && (isTermOrig(buf, tgt) || isTermPatched(buf, tgt)))
      counts.set(tgt, (counts.get(tgt) || 0) + 1);
    i += 1;
  }
  let best = null;
  for (const [t, c] of counts) if (!best || c > counts.get(best)) best = t;
  if (best !== null) return best;
  let t = ts;
  for (;;) {
    t = buf.indexOf(TERM_HEAD, t, te);
    if (t < 0) return null;
    if (isTermOrig(buf, t)) return t;
    t += 1;
  }
}

function termPayload(buf, t) {
  const d1 = buf.readUInt32LE(t + 9), d2 = buf.readUInt32LE(t + 20);
  const p = Buffer.alloc(32);
  TERM_PATCHED.copy(p, 0);
  p.writeUInt32LE((d1 - 4) >>> 0, 13);
  Buffer.from("4889C189F2FF15", "hex").copy(p, 17);
  p.writeUInt32LE((d2 - 4) >>> 0, 24);
  TERM_TAIL.copy(p, 28);
  return p;
}

function psQuote(s) { return "'" + s.replace(/'/g, "''") + "'"; }

// cross-platform sleep (Windows has no `sleep` command)
function sleepSync(ms) { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); }

function launchTest(dllDir, key) {
  const exe = path.join(dllDir, "chrome.exe");
  const prof = path.join(dllDir, ".repatch_verify");
  const parent = path.basename(path.dirname(path.resolve(dllDir)));
  const filt = "*" + (parent || "cloakbrowser") + "*";
  const kill = `Get-Process chrome -EA SilentlyContinue | ? {$_.Path -like ${psQuote(filt)}} | Stop-Process -Force`;
  console.log("[verify] killing old instances ...");
  try { execSync(`powershell -NoProfile -Command ${psQuote(kill)}`); } catch {}
  sleepSync(2000);
  try { fs.rmSync(prof, { recursive: true, force: true }); } catch {}
  const env = Object.assign({}, process.env);
  if (key) env.CLOAKBROWSER_LICENSE_KEY = key;
  console.log("[verify] launching with fresh profile ...");
  spawn(exe, ["--user-data-dir=" + prof, "--no-first-run", "--no-default-browser-check"],
    { env, detached: true, stdio: "ignore" }).unref();
  sleepSync(10000);
  let ids = "";
  try {
    ids = execSync(`powershell -NoProfile -Command ${psQuote(
      `Get-Process chrome -EA SilentlyContinue | ? {$_.Path -like ${psQuote(filt)} -and $_.MainWindowHandle -ne 0} | Select -Expand Id`)}`).toString().trim();
  } catch {}
  console.log("[verify] window PID(s): " + (ids || "NONE"));
  try { execSync(`powershell -NoProfile -Command ${psQuote(kill)}`); } catch {}
  try { fs.rmSync(prof, { recursive: true, force: true }); } catch {}
  return ids ? ids.split(/\s+/) : [];
}

function main() {
  const argv = process.argv.slice(2);
  const flags = new Set(argv.filter(a => a.startsWith("--")));
  const pos = argv.filter(a => !a.startsWith("--"));
  const keyIdx = argv.indexOf("--key");
  const key = keyIdx >= 0 && argv[keyIdx + 1] ? argv[keyIdx + 1] : DEFAULT_KEY;
  if (!pos.length) { console.error("usage: node repatch.js <dir|dll> [--scan] [--verify] [--no-backup] [--key K]"); process.exit(1); }

  let dll = pos[0];
  if (fs.statSync(dll).isDirectory()) dll = path.join(dll, "chrome.dll");
  console.log("== repatch.js ==");
  console.log("dll: " + dll);

  const buf = fs.readFileSync(dll);
  const [ts, te] = textBounds(buf);
  console.log(".text file range: 0x" + ts.toString(16) + " - 0x" + te.toString(16));

  const [guard, entry] = findBlockuntil(buf, ts, te);
  if (entry === null) { console.error("[!] BlockUntil entry NOT FOUND"); process.exit(1); }
  console.log("BlockUntil: guard @ 0x" + guard.toString(16) + "  entry @ 0x" + entry.toString(16));

  const blockCalls = scanCallers(buf, ts, te, entry);
  console.log("BlockUntil callers: " + (blockCalls.map(c => "0x" + c.toString(16)).join(", ") || "(none)"));

  const [start, startCall] = findStart(buf, blockCalls);
  const startCalls = start !== null ? scanCallers(buf, ts, te, start) : [];
  if (start !== null) console.log("Start: target 0x" + start.toString(16) + "  (call @ 0x" + startCall.toString(16) + ")  callers: " + startCalls.map(c => "0x" + c.toString(16)).join(", "));
  else console.log("[!] Start NOT FOUND");

  const term = findTerminate(buf, ts, te, entry);
  if (term !== null) {
    const kind = isTermPatched(buf, term) ? "patched" : isTermOrig(buf, term) ? "original" : "?";
    console.log("Terminate trampoline: 0x" + term.toString(16) + " (" + kind + ")");
  } else console.log("[!] Terminate trampoline NOT FOUND");

  const already = buf[entry] === 0xC3 && term !== null && isTermPatched(buf, term) && blockCalls.length === 0;
  if (flags.has("--scan")) { console.log("--scan: done (no writes)"); process.exit(entry && (start !== null || already) && term !== null ? 0 : 1); }
  if (start === null && !already) { console.error("[!] Start NOT FOUND (fail-closed)"); process.exit(1); }

  if (!flags.has("--no-backup")) {
    const bak = dll + ".bak";
    if (!fs.existsSync(bak)) { console.log("[backup] " + bak); fs.copyFileSync(dll, bak); }
  }

  const fd = fs.openSync(dll, "r+");
  try {
    if (term !== null && isTermOrig(buf, term)) {
      fs.writeSync(fd, termPayload(buf, term), 0, 32, term);
      console.log("[A] terminate guard written @ 0x" + term.toString(16) + " (32 bytes)");
    } else if (term !== null && isTermPatched(buf, term)) console.log("[A] terminate guard: already patched");
    else console.log("[A] terminate: state unknown — left alone");

    if (buf[entry] !== 0xC3) { fs.writeSync(fd, Buffer.from([0xC3]), 0, 1, entry); console.log("[B] BlockUntil entry -> C3 @ 0x" + entry.toString(16)); }
    else console.log("[B] BlockUntil entry: already C3");

    const sites = [...new Set([...blockCalls, ...startCalls])].sort((a, b) => a - b);
    for (const off of sites) {
      if (buf.compare(Buffer.from("9090909090", "hex"), 0, 5, off, off + 5) === 0) { console.log("[C] call @ 0x" + off.toString(16) + ": already NOP"); continue; }
      if (buf[off] !== 0xE8) { console.log("[C] call @ 0x" + off.toString(16) + ": NOT E8 — skipped!"); continue; }
      fs.writeSync(fd, Buffer.from("9090909090", "hex"), 0, 5, off);
      console.log("[C] NOP @ 0x" + off.toString(16));
    }
  } finally { fs.closeSync(fd); }

  const v = fs.readFileSync(dll);
  let ok = true;
  if (term !== null && !isTermPatched(v, term)) { console.log("[v] terminate NOT patched!"); ok = false; }
  if (v[entry] !== 0xC3) { console.log("[v] BlockUntil entry NOT C3!"); ok = false; }
  for (const off of [...new Set([...blockCalls, ...startCalls])])
    if (v.compare(Buffer.from("9090909090", "hex"), 0, 5, off, off + 5) !== 0) { console.log("[v] call @ 0x" + off.toString(16) + " NOT NOP!"); ok = false; }
  console.log("[v] byte verification: " + (ok ? "OK" : "FAILED"));
  if (!ok) process.exit(2);

  if (flags.has("--verify")) {
    const ids = launchTest(path.dirname(path.resolve(dll)), key);
    if (!ids.length) { console.log("[verify] NO WINDOW — check REPATCH.md §7"); process.exit(2); }
    console.log("[verify] WINDOW OK");
  }
  console.log("== done ==");
}

main();
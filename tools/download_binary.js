#!/usr/bin/env node
/**
 * download_binary.js — Download + extract the CloakBrowser stealth binary
 * (license-validated, signed, from cloakbrowser.dev CDN) via the cloakbrowser
 * package, then print the binary directory (chrome.exe + chrome.dll).
 *
 * Usage:  CLOAK_LICENSE_KEY=cb_... node tools/download_binary.js
 * Output: chrome.exe: <path>
 *         BINARY_DIR=<path>
 */
import { ensureBinary } from "cloakbrowser";
import path from "path";

const key = process.env.CLOAK_LICENSE_KEY;
if (!key) {
  console.error("CLOAK_LICENSE_KEY env var is required (the free/paid CloakBrowser key).");
  process.exit(1);
}

const binPath = await ensureBinary(key);
const dir = path.dirname(binPath);
console.log("chrome.exe: " + binPath);
console.log("BINARY_DIR=" + dir);
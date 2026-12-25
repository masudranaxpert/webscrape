#!/usr/bin/env node
/*
 * cloak_check.js — CloakBrowser feature deep-check via chromedriver
 *  A: fingerprint + IP/location (what does the outside see?)
 *  B: torrentbd.net          (loads? protection?)
 *  C: cinefreak.net          (movie -> download link -> Turnstile solve)
 *  D: dash.cloudflare.com/sign-up (email+password -> "Let us know you are human" Turnstile)
 * Screenshots -> .probe/shots/
 */
"use strict";
const http = require("http");
const fs = require("fs");
const path = require("path");

const PORT = 9515;
const SHOTS = path.resolve(__dirname, "shots");
const EREF = "element-6066-11e4-a52e-4f735466cecf";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
fs.mkdirSync(SHOTS, { recursive: true });
let shotN = 0;

function req(method, p, body) {
  return new Promise((res, rej) => {
    const data = body ? JSON.stringify(body) : null;
    const r = http.request({
      host: "127.0.0.1", port: PORT, path: p, method,
      headers: data ? { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(data) } : {},
    }, (resp) => {
      let b = "";
      resp.on("data", (c) => (b += c));
      resp.on("end", () => { let j; try { j = JSON.parse(b); } catch { j = b; } res({ status: resp.statusCode, body: j }); });
    });
    r.on("error", rej);
    if (data) r.write(data);
    r.end();
  });
}

let SID = null;
const url = (p) => `/session/${SID}${p}`;

async function shot(name) {
  const r = await req("GET", url("/screenshot"));
  if (r.body && r.body.value) {
    const f = path.join(SHOTS, String(++shotN).padStart(2, "0") + "_" + name + ".png");
    fs.writeFileSync(f, Buffer.from(r.body.value, "base64"));
    console.log("  [shot] " + path.basename(f));
  } else console.log("  [shot] FAILED " + name);
}
async function nav(u) {
  console.log("  [nav] " + u);
  const r = await req("POST", url("/url"), { url: u });
  if (r.status !== 200) console.log("  [nav] " + r.status + " " + JSON.stringify(r.body).slice(0, 160));
  await sleep(6000);
}
const curUrl = async () => (await req("GET", url("/url"))).body?.value;
async function exec(script, args = []) {
  const r = await req("POST", url("/execute/sync"), { script, args });
  return r.body?.value;
}
async function findEl(using, value) {
  const r = await req("POST", url("/element"), { using, value });
  return r.body?.value?.[EREF] || null;
}
const clickEl = async (eid) => (await req("POST", url(`/element/${eid}/click`))).status;
async function typeEl(eid, text) { return (await req("POST", url(`/element/${eid}/value`), { text })).status; }
const switchFrame = async (fid) => (await req("POST", url("/frame"), { id: fid })).status;

async function solveTurnstile(tag) {
  let f = await findEl("css selector", 'iframe[src*="challenges.cloudflare.com"]');
  if (!f) { console.log(`  [${tag}] no turnstile iframe`); return false; }
  console.log(`  [${tag}] turnstile iframe found — switching in ...`);
  await switchFrame(f);
  await sleep(2500);
  let cb = await findEl("css selector", "label.cb-c") || await findEl("css selector", "input.cb-i") || await findEl("css selector", "label");
  console.log(`  [${tag}] checkbox: ${cb ? "found" : "NOT FOUND"}`);
  if (cb) { await clickEl(cb); console.log(`  [${tag}] clicked`); }
  await sleep(7000);
  // state inside iframe?
  const st = await exec(`return document.body ? document.body.innerText.slice(0,120) : "(no body)"`).catch(() => "?");
  console.log(`  [${tag}] iframe text: ${JSON.stringify(st)}`);
  await switchFrame(null);
  return true;
}

async function main() {
  console.log("== session ==");
  let s = await req("POST", "/session", {
    capabilities: { alwaysMatch: { "goog:chromeOptions": {
      binary: "D:\\Project\\Habib\\cloakbrowser-bin\\extracted\\chrome.exe",
      args: ["--user-data-dir=D:\\Project\\Habib\\cloakbrowser-bin\\extracted\\s8", "--no-first-run", "--no-default-browser-check"],
    } } },
  });
  if (!s.body?.value?.sessionId) { console.log("session FAIL " + JSON.stringify(s.body).slice(0, 300)); process.exit(1); }
  SID = s.body.value.sessionId;
  console.log("  sid=" + SID);

  // ================= A: fingerprint + IP/location =================
  console.log("== A: fingerprint + location ==");
  await nav("https://ipinfo.io/json");
  const ipjson = await exec("return document.body.innerText.slice(0,600)");
  console.log("  ipinfo says: " + JSON.stringify(ipjson));
  const fp = await exec(`return {
    ua: navigator.userAgent,
    platform: navigator.platform,
    langs: (navigator.languages||[]).join(","),
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    webgl: (function(){try{var c=document.createElement("canvas");var gl=c.getContext("webgl");var d=gl.getExtension("WEBGL_debug_renderer_info");return gl.getParameter(d.UNMASKED_VENDOR_WEBGL)+" | "+gl.getParameter(d.UNMASKED_RENDERER_WEBGL);}catch(e){return String(e)}})(),
    plugins: navigator.plugins.length,
    screen: screen.width+"x"+screen.height+"@"+(window.devicePixelRatio||1),
    touch: navigator.maxTouchPoints,
    hwcon: navigator.hardwareConcurrency,
    cookie: navigator.cookieEnabled,
    doNotTrack: navigator.doNotTrack
  }`);
  console.log("  fingerprint: " + JSON.stringify(fp, null, 1));
  await shot("A_ipinfo");

  // ================= B: torrentbd.net =================
  console.log("== B: torrentbd.net ==");
  await nav("https://torrentbd.net/");
  console.log("  url: " + (await curUrl()));
  console.log("  title: " + (await exec("return document.title")));
  const bodyB = await exec("return document.body.innerText.slice(0,400)");
  console.log("  body: " + JSON.stringify(bodyB));
  const tsB = await findEl("css selector", 'iframe[src*="challenges.cloudflare.com"]');
  console.log("  turnstile on page: " + (tsB ? "PRESENT" : "none"));
  await shot("B_torrentbd");

  // ================= C: cinefreak.net =================
  console.log("== C: cinefreak.net ==");
  await nav("https://cinefreak.net/");
  console.log("  url: " + (await curUrl()));
  console.log("  title: " + (await exec("return document.title")));
  const movies = await exec(`return [...document.querySelectorAll("a")].filter(a=>a.offsetParent && a.href && !/^javascript/.test(a.href)).map(a=>({t:(a.innerText||"").trim().replace(/\\s+/g," ").slice(0,60), h:a.href})).filter(x=>x.t.length>3).slice(0,12)`);
  console.log("  links: " + JSON.stringify(movies, null, 1));
  await shot("C_cinefreak_home");
  // click first plausible movie/post link
  const mv = (movies || []).find(m => !/cinefreak\.net\/(category|tag|about|contact|privacy|dmca)/i.test(m.h)) || (movies || [])[0];
  if (mv) {
    console.log("  opening: " + mv.t + " -> " + mv.h);
    await nav(mv.h);
    console.log("  url: " + (await curUrl()));
    console.log("  title: " + (await exec("return document.title")));
    const bodyC = await exec("return document.body.innerText.slice(0,600)");
    console.log("  body: " + JSON.stringify(bodyC));
    await shot("C_movie_page");
    // turnstile on the movie page?
    await solveTurnstile("C-movie");
    await shot("C_after_ts");
    // extract download links
    const dl = await exec(`return [...document.querySelectorAll("a")].filter(a=>/download|mega|googlework|mediafire|1fichier|link|gofile|pixeldrain|turbobit| Uploaded|file/i.test((a.innerText||"")+" "+(a.href||"")) && a.offsetParent).map(a=>({t:(a.innerText||"").trim().slice(0,50), h:a.href})).slice(0,15)`);
    console.log("  DOWNLOAD LINKS: " + JSON.stringify(dl, null, 1));
    // any turnstile after solve revealed links?
    const tsC2 = await findEl("css selector", 'iframe[src*="challenges.cloudflare.com"]');
    if (tsC2) { console.log("  second turnstile — solving ..."); await solveTurnstile("C-2"); }
    const dl2 = await exec(`return [...document.querySelectorAll("a")].filter(a=>/download|mega|googlework|mediafire|1fichier|gofile|pixeldrain|turbobit/i.test((a.innerText||"")+" "+(a.href||"")) && a.offsetParent).map(a=>({t:(a.innerText||"").trim().slice(0,50), h:a.href})).slice(0,15)`);
    console.log("  DOWNLOAD LINKS (after ts): " + JSON.stringify(dl2, null, 1));
  } else console.log("  no movie link found");

  // ================= D: CF sign-up + Turnstile =================
  console.log("== D: dash.cloudflare.com/sign-up ==");
  await nav("https://dash.cloudflare.com/sign-up");
  console.log("  url: " + (await curUrl()));
  await shot("D_signup");
  let email = await findEl("css selector", 'input[type="email"], input[name="account[name]"], input[id*="email"]');
  console.log("  email field: " + (email ? "found" : "NOT FOUND"));
  if (email) {
    const fake = "cloak.qa." + Date.now().toString(36) + "@outlook.com";
    console.log("  typing: " + fake);
    await typeEl(email, fake);
    await sleep(1000);
  }
  let pass = await findEl("css selector", 'input[type="password"]');
  console.log("  password field: " + (pass ? "found" : "NOT FOUND"));
  if (pass) { await typeEl(pass, "Cloak!Test2026"); await sleep(1000); }
  await shot("D_filled");
  // submit
  let btn = await findEl("css selector", 'button[type="submit"]');
  if (btn) { console.log("  clicking submit ..."); await clickEl(btn); await sleep(7000); }
  console.log("  after submit: " + (await curUrl()));
  const bodyD = await exec("return document.body.innerText.slice(0,400)");
  console.log("  body: " + JSON.stringify(bodyD));
  await shot("D_after_submit");
  // "Let us know you are human" turnstile
  const tsD = await findEl("css selector", 'iframe[src*="challenges.cloudflare.com"]');
  console.log("  signup turnstile: " + (tsD ? "PRESENT" : "none"));
  if (tsD) {
    await solveTurnstile("D");
    await shot("D_ts_solved");
    // submit again
    btn = await findEl("css selector", 'button[type="submit"]');
    if (btn) { console.log("  re-submitting ..."); await clickEl(btn); await sleep(8000); }
    console.log("  final url: " + (await curUrl()));
    console.log("  final body: " + JSON.stringify(await exec("return document.body.innerText.slice(0,400)")));
    await shot("D_final");
  }

  console.log("== done ==");
}
main().catch((e) => { console.error("FATAL", e); process.exit(1); });
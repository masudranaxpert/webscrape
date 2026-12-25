#!/usr/bin/env node
/*
 * cinefreak_dl7.js — force render -> solved buttons -> click "Instant Download"
 *   -> that /f/ page asks the server for the Google Drive link -> extract it.
 */
"use strict";
const http = require("http");
const fs = require("fs");
const path = require("path");
const PORT = 9515;
const SHOTS = path.resolve(__dirname, "shots");
const CC = process.argv[2] || "https://cinecloud.top/f/8MO_0q3QODBoxLARq-p-REFjRLACZL67ra-GUwyVZOIvt2Ruqjpzxocq27uA9w";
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
  if (r.body?.value) {
    const f = path.join(SHOTS, String(++shotN).padStart(2, "0") + "_" + name + ".png");
    fs.writeFileSync(f, Buffer.from(r.body.value, "base64"));
    console.log("  [shot] " + path.basename(f));
  } else console.log("  [shot] FAILED " + name);
}
async function nav(u) {
  console.log("  [nav] " + u);
  const r = await req("POST", url("/url"), { url: u });
  if (r.status !== 200) console.log("  [nav] " + r.status + " " + JSON.stringify(r.body).slice(0, 160));
  await sleep(7000);
}
async function exec(script, args = []) { return (await req("POST", url("/execute/sync"), { script, args })).body?.value; }

const FORCE_RENDER = `
  if (typeof window.turnstile === "undefined") return "no api";
  var el = document.querySelector(".cf-turnstile");
  if (!el) return "no container";
  try {
    var t = window.turnstile.render(el, {
      sitekey: el.getAttribute("data-sitekey") || "0x4AAAAAAFUBbDesHlySPLsN",
      callback: function (tok) { window.__tsToken = tok; if (window.cfTsDone) window.cfTsDone(tok); },
      "error-callback": function (e) { window.__tsError = String(e); },
      theme: "light"
    });
    return "rendered " + t;
  } catch (e) { return "err " + e; }
`;

async function solvePage(tag) {
  console.log(`  [${tag}] force render: ` + (await exec(FORCE_RENDER)));
  for (let i = 0; i < 6; i++) {
    await sleep(4000);
    const st = await exec(`return { tok: window.__tsToken ? String(window.__tsToken).length : -1,
      verifying: /verifying you are human/i.test(document.body.innerText),
      btns: [...document.querySelectorAll("a,button")].filter(b=>b.offsetParent).length }`);
    console.log(`  [${tag}] t+${(i+1)*4}s tok=${st.tok} verifying=${st.verifying} btns=${st.btns}`);
    if (st.tok > 0) return true;
  }
  return false;
}

async function main() {
  console.log("== session ==");
  let s = await req("POST", "/session", {
    capabilities: { alwaysMatch: { "goog:chromeOptions": {
      binary: "D:\\Project\\Habib\\cloakbrowser-bin\\extracted\\chrome.exe",
      args: ["--user-data-dir=D:\\Project\\Habib\\cloakbrowser-bin\\extracted\\s15", "--no-first-run", "--no-default-browser-check"],
    } } },
  });
  if (!s.body?.value?.sessionId) { console.log("session FAIL " + JSON.stringify(s.body).slice(0, 300)); process.exit(1); }
  SID = s.body.value.sessionId;

  // ---- page 1: solve + buttons ----
  await nav(CC);
  await solvePage("p1");
  const btns1 = await exec(`return [...document.querySelectorAll("a,button")].filter(b=>b.offsetParent)
    .map(b=>({t:(b.innerText||"").trim().replace(/\\s+/g," ").slice(0,40), h:(b.href||"").slice(0,110)})).slice(0,20)`);
  console.log("== PAGE 1 BUTTONS ==");
  (btns1||[]).forEach((b,i)=>console.log(`  [${i}] ${b.t}  ${b.h}`));
  await shot("p1_buttons");

  // ---- click Instant Download ----
  const idl = (btns1||[]).find(b=>/Instant Download/i.test(b.t));
  if (!idl) { console.log("  no Instant Download button"); return; }
  console.log("== clicking: " + idl.t + "  " + idl.h);
  console.log("  js-click: " + (await exec(`var a=[...document.querySelectorAll("a,button")].find(a=>/Instant Download/i.test((a.innerText||""))&&a.offsetParent); if(a){a.click(); return "clicked";} return "nf";`)));
  await sleep(8000);
  let h = (await req("GET", url("/window/handles"))).body?.value || [];
  console.log("  handles: " + JSON.stringify(h));
  if (h.length > 1) { await req("POST", url("/window"), { handle: h[h.length-1] }); await sleep(5000); }
  console.log("  url: " + (await req("GET", url("/url"))).body?.value);
  console.log("  title: " + (await exec("return document.title")));

  // ---- page 2: Instant Download /f/ page ----
  const d1 = await exec(`return {
    body: document.body.innerText.replace(/\\n{2,}/g,"\\n").slice(0,900),
    btns: [...document.querySelectorAll("a,button")].filter(b=>b.offsetParent).map(b=>({t:(b.innerText||"").trim().replace(/\\s+/g," ").slice(0,40), h:(b.href||"").slice(0,110)})).slice(0,25),
    ts: typeof window.turnstile, tsBox: !!document.querySelector(".cf-turnstile"), iframes: document.querySelectorAll("iframe").length
  }`);
  console.log("== PAGE 2 (Instant Download) ==");
  console.log("  ts: " + d1.ts + "  tsBox: " + d1.tsBox + "  iframes: " + d1.iframes);
  console.log("  body: " + JSON.stringify(d1.body));
  (d1.btns||[]).forEach((b,i)=>console.log(`    [${i}] ${b.t}  ${b.h}`));
  await shot("p2_idl");

  // solve page 2 if needed
  if (d1.tsBox) await solvePage("p2");

  const d2 = await exec(`return {
    body: document.body.innerText.replace(/\\n{2,}/g,"\\n").slice(0,900),
    btns: [...document.querySelectorAll("a,button")].filter(b=>b.offsetParent).map(b=>({t:(b.innerText||"").trim().replace(/\\s+/g," ").slice(0,40), h:(b.href||"").slice(0,110)})).slice(0,25)
  }`);
  console.log("== PAGE 2 after solve ==");
  console.log("  body: " + JSON.stringify(d2.body));
  (d2.btns||[]).forEach((b,i)=>console.log(`    [${i}] ${b.t}  ${b.h}`));
  await shot("p2_solved");

  // ---- GDrive link? ----
  const gd = (d2.btns||[]).filter(b=>/drive\.google|docs\.google/i.test(b.h));
  console.log("== GDRIVE CANDIDATES: " + JSON.stringify(gd, null, 1));
  if (gd.length) {
    console.log("  clicking GDrive link ...");
    console.log("  js-click: " + (await exec(`var a=[...document.querySelectorAll("a")].find(a=>/drive\\.google/i.test(a.href)&&a.offsetParent); if(a){a.click(); return "clicked";} return "nf";`)));
    await sleep(8000);
    h = (await req("GET", url("/window/handles"))).body?.value || [];
    if (h.length > 1) { await req("POST", url("/window"), { handle: h[h.length-1] }); await sleep(6000); }
    console.log("  GDRIVE url: " + (await req("GET", url("/url"))).body?.value);
    console.log("  GDRIVE title: " + (await exec("return document.title")));
    console.log("  GDRIVE body: " + JSON.stringify(await exec("return document.body.innerText.slice(0,400)")));
    await shot("gdrive");
  }
  console.log("== done ==");
}
main().catch((e) => { console.error("FATAL", e); process.exit(1); });
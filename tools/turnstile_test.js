#!/usr/bin/env node
/*
 * turnstile_test.js — deep CAPTCHA/Turnstile check via chromedriver (W3C REST)
 * Phase 1: https://demo.cloudflare.com/products/turnstile  (widget solve)
 * Phase 2: https://dash.cloudflare.com/register             (fake email + turnstile + signup)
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
      resp.on("end", () => {
        let j;
        try { j = JSON.parse(b); } catch { j = b; }
        res({ status: resp.statusCode, body: j });
      });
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
    return f;
  }
  console.log("  [shot] FAILED " + name);
  return null;
}

async function nav(u) {
  console.log("  [nav] " + u);
  const r = await req("POST", url("/url"), { url: u });
  if (r.status !== 200) console.log("  [nav] status " + r.status + " " + JSON.stringify(r.body).slice(0, 200));
  await sleep(6000);
}

async function curUrl() {
  const r = await req("GET", url("/url"));
  return r.body && r.body.value;
}

async function exec(script, args = []) {
  const r = await req("POST", url("/execute/sync"), { script, args });
  return r.body && r.body.value;
}

async function findEl(using, value) {
  const r = await req("POST", url("/element"), { using, value });
  if (r.body && r.body.value && r.body.value[EREF]) return r.body.value[EREF];
  return null;
}

async function clickEl(eid) {
  const r = await req("POST", url(`/element/${eid}/click`));
  return r.status;
}

async function typeEl(eid, text) {
  const r = await req("POST", url(`/element/${eid}/value`), { text });
  return r.status;
}

async function switchFrame(fid) {
  const r = await req("POST", url("/frame"), { id: fid });
  return r.status;
}

async function main() {
  // ---- session ----
  console.log("== phase 0: chromedriver session ==");
  let s = await req("POST", "/session", {
    capabilities: {
      alwaysMatch: {
        "goog:chromeOptions": {
          binary: "D:\\Project\\Habib\\cloakbrowser-bin\\extracted\\chrome.exe",
          args: ["--user-data-dir=D:\\Project\\Habib\\cloakbrowser-bin\\extracted\\s7",
                 "--no-first-run", "--no-default-browser-check"],
        },
      },
    },
  });
  if (!s.body || !s.body.value) { console.log("session FAIL: " + JSON.stringify(s.body).slice(0, 300)); process.exit(1); }
  SID = s.body.value.sessionId;
  if (!SID) { console.log("session FAIL (no sid): " + JSON.stringify(s.body).slice(0, 400)); process.exit(1); }
  const caps = s.body.value.capabilities || {};
  console.log("  sid=" + SID + "  proc=" + (caps["goog:processID"] || "?"));

  // ================= PHASE 1: Turnstile demo =================
  console.log("== phase 1: Turnstile demo ==");
  await nav("https://developers.cloudflare.com/turnstile/try-turnstile/");
  let widget = await exec(`return !!document.querySelector('.cf-turnstile, [data-sitekey], iframe[src*="challenges.cloudflare.com"]')`);
  if (!widget) {
    console.log("  no widget (DNS?) — retry in 5s ...");
    await sleep(5000);
    await nav("https://developers.cloudflare.com/turnstile/try-turnstile/");
    widget = await exec(`return !!document.querySelector('.cf-turnstile, [data-sitekey], iframe[src*="challenges.cloudflare.com"]')`);
  }
  console.log("  url: " + (await curUrl()));
  console.log("  title: " + (await exec("return document.title")));
  console.log("  widget node present: " + widget);
  await shot("ts_demo");

  // find turnstile iframe
  let tsFrame = await findEl("css selector", 'iframe[src*="challenges.cloudflare.com"]');
  if (!tsFrame) {
    console.log("  no challenges iframe yet — waiting 5s ...");
    await sleep(5000);
    tsFrame = await findEl("css selector", 'iframe[src*="challenges.cloudflare.com"]');
  }
  console.log("  turnstile iframe: " + (tsFrame ? tsFrame.slice(0, 16) + "..." : "NOT FOUND"));

  if (tsFrame) {
    console.log("  [frame] switching into turnstile ...");
    let st = await switchFrame(tsFrame);
    console.log("  [frame] switch status " + st);
    await sleep(2500);
    // look for the checkbox label inside
    let cb = await findEl("css selector", "label.cb-c");
    if (!cb) cb = await findEl("css selector", "input.cb-i");
    if (!cb) cb = await findEl("css selector", "label");
    console.log("  [frame] checkbox: " + (cb ? cb.slice(0, 16) + "..." : "NOT FOUND"));
    if (cb) {
      console.log("  [frame] clicking checkbox ...");
      st = await clickEl(cb);
      console.log("  [frame] click status " + st);
    } else {
      // fallback: click iframe centre via actions
      console.log("  [frame] fallback: pointer click at iframe centre");
      const rect = await exec(`var f=document.querySelector('iframe[src*="challenges.cloudflare.com"]'); var r=f.getBoundingClientRect(); return {x:r.x+r.width/2, y:r.y+r.height/2};`);
      console.log("  [frame] centre: " + JSON.stringify(rect));
    }
    await sleep(6000);
    await shot("ts_after_click");
    // back to default content
    await switchFrame(null);
    await sleep(1000);
  }

  // token?
  const token = await exec(`var i=document.querySelector('input[name="cf-turnstile-response"],textarea[name="cf-turnstile-response"]'); return i? i.value.slice(0,80)+"...(len "+i.value.length+")" : "(no response input)"`);
  console.log("  TOKEN: " + token);
  // widget state text on page
  const stateTxt = await exec(`var b=document.body.innerText; var m=b.match(/(success|error|expired|challenge|timeout|interactive)[^\\n]{0,60}/i); return m?m[0]:"(no state text)"`);
  console.log("  state text: " + stateTxt);
  await shot("ts_state");

  // ================= PHASE 2: Cloudflare register =================
  console.log("== phase 2: dash.cloudflare.com/register ==");
  await nav("https://dash.cloudflare.com/register");
  let u2 = await curUrl();
  console.log("  url: " + u2);
  if (u2 && u2.indexOf("/login") >= 0) {
    console.log("  -> login page; dumping signup candidates ...");
    const cands = await exec(`return [...document.querySelectorAll('a,button')].filter(e=>/sign ?up/i.test(e.innerText||'')).map(e=>({tag:e.tagName,text:(e.innerText||'').trim().slice(0,40),href:e.href||'',vis:e.offsetParent!==null}))`);
    console.log("  candidates: " + JSON.stringify(cands));
    const clicked = await exec(`var e=[...document.querySelectorAll('a,button')].find(e=>/sign ?up/i.test(e.innerText||'')&&e.offsetParent); if(e){e.click(); return e.tagName+':'+(e.innerText||'').trim().slice(0,30);} return null;`);
    console.log("  JS-clicked: " + clicked);
    await sleep(6000);
    console.log("  after signup: " + (await curUrl()));
    const body2 = await exec(`return document.body.innerText.slice(0,300)`);
    console.log("  body now: " + JSON.stringify(body2));
  }
  console.log("  title: " + (await exec("return document.title")));
  await shot("cf_reg");

  // email field
  let email = await findEl("css selector", 'input[type="email"]');
  if (!email) email = await findEl("css selector", 'input[name="email"], input[name="account[name]"], input[id*="email"]');
  console.log("  email field: " + (email ? email.slice(0, 16) + "..." : "NOT FOUND"));
  if (email) {
    const fake = "cloak.qa." + Date.now().toString(36) + "@outlook.com";
    console.log("  typing fake email: " + fake);
    await typeEl(email, fake);
    await sleep(1500);
  }
  await shot("cf_email_typed");

  // turnstile on register page?
  let ts2 = await findEl("css selector", 'iframe[src*="challenges.cloudflare.com"]');
  console.log("  register turnstile: " + (ts2 ? "present" : "not present (may appear after interaction)"));
  if (ts2) {
    await switchFrame(ts2);
    await sleep(2000);
    let cb2 = await findEl("css selector", "label.cb-c") || await findEl("css selector", "input.cb-i");
    console.log("  [frame] checkbox: " + (cb2 ? "found" : "NOT FOUND"));
    if (cb2) { await clickEl(cb2); console.log("  [frame] clicked"); }
    await sleep(6000);
    await shot("cf_ts_solved");
    await switchFrame(null);
    await sleep(1000);
  }

  // submit
  let btn = await findEl("css selector", 'button[type="submit"]');
  if (!btn) btn = await findEl("css selector", 'button');
  console.log("  submit button: " + (btn ? (btn.slice ? btn.slice(0, 16) + "..." : btn) : "NOT FOUND"));
  const btnTxt = btn ? await exec(`var e=arguments[0]; return e? e.innerText : ""`, [btn]) : "";
  console.log("  button text: " + JSON.stringify(btnTxt));
  if (btn) {
    console.log("  clicking submit ...");
    await clickEl(btn);
    await sleep(8000);
  }
  console.log("  final url: " + (await curUrl()));
  console.log("  final title: " + (await exec("return document.title")));
  const bodyTxt = await exec(`return document.body.innerText.slice(0,400)`);
  console.log("  body: " + JSON.stringify(bodyTxt));
  await shot("cf_after_submit");

  console.log("== done ==");
}

main().catch((e) => { console.error("FATAL", e); process.exit(1); });
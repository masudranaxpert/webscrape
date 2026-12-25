# CloakBrowser License-Removal

This branch contains **only the CloakBrowser patch files** — no web-scraper code.
A push triggers GitHub Actions to download the latest CloakBrowser stealth
binary, remove the license gate, and publish the patched browser as a release.

| File | Purpose |
|---|---|
| `repatch.py` | Signature-based license removal (main patcher) |
| `repatch.js` | Node.js twin (identical logic) |
| `tools/download_binary.js` | cloakbrowser package → license-validated binary download |
| `.github/workflows/patch-cloakbrowser.yml` | push → download → patch → package → release |
| `REPATCH.md` | **Full runbook** — method, patch bytes, tools, troubleshooting |

## Secret (one-time setup)

**Settings → Secrets and variables → Actions → New repository secret**

- **Name:** `CLOAK_LICENSE_KEY`
- **Value:** your CloakBrowser license key (`cb_...`)

The workflow reads it as `${{ secrets.CLOAK_LICENSE_KEY }}` → `ensureBinary` →
license-validated signed binary from the cloakbrowser.dev CDN. The key is never
in the code.

## Usage

```bash
# local patch
py -3 repatch.py <extracted-dir-or-chrome.dll> [--scan] [--verify]

# GitHub: push to this branch → Actions → Patch CloakBrowser → Releases
```

The release asset `cloakbrowser-patched.7z` is the license-free browser:
window opens, unlimited sessions, zero server round-trips.
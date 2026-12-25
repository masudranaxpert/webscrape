# CloakBrowser License-Removal

এই branch-এ শুধু **CloakBrowser patch-এর ফাইল** — web-scraper-এর কিছু নেই।
Push করলে GitHub Actions নতুন CloakBrowser binary download করে license-removed
করে **release-এ `cloakbrowser-patched.7z`** দেয়।

| ফাইল | কাজ |
|---|---|
| `repatch.py` | Signature-based license removal (মূল patcher) |
| `repatch.js` | একই logic-এর Node twin |
| `tools/download_binary.js` | cloakbrowser package → license-validated binary download |
| `.github/workflows/patch-cloakbrowser.yml` | push → download → patch → package → release |
| `REPATCH.md` | **Full runbook** — পদ্ধতি, patch byte, tools, troubleshooting |

## Secret (একবার সেটআপ)

**Settings → Secrets and variables → Actions → New repository secret**
- Name: `CLOAK_LICENSE_KEY`
- Value: তোমার CloakBrowser license key (`cb_...`)

## Usage

```bash
# local patch
py -3 repatch.py <extracted-dir-or-chrome.dll> [--scan] [--verify]

# GitHub: push to this branch → Actions → Patch CloakBrowser → Releases
```
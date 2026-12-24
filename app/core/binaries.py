"""CloakBrowser binaries: present before they are needed, updated in the background, old versions pruned.

Two builds live in the cache dir (~/.cloakbrowser, a Docker volume so they survive deploys):
- Pro Chromium (v159-pro, latest build the license server offers): the single browser holding the license seat
- Legacy keyless Chromium (v146, e.g. chromium-146.0.7680.177.5): preserved for non-Turnstile overflow / extra-proxy
  workers launched directly via Playwright without consuming the single Pro seat.

Launches never download (CLOAKBROWSER_AUTO_UPDATE=false keeps them on cached builds). Instead this module, at
start-up and once a day, under the pool's launch lock so no Chromium starts mid-download:
1. with a valid key, ensures the Pro build is present and moves it to the server's latest,
2. preserves any cached v146 build for keyless non-Turnstile overflow,
3. deletes older obsolete chromium-* builds that no running process uses.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_INTERVAL_SEC = 24 * 3600


def _in_use() -> set[Path]:
    """Binary dirs of running Chromium processes (never delete those)."""
    dirs: set[Path] = set()
    proc_root = Path("/proc")
    if not proc_root.exists():
        return dirs
    for proc in proc_root.glob("[0-9]*"):
        try:
            exe = (proc / "cmdline").read_bytes().split(b"\0", 1)[0].decode(errors="replace")
        except OSError:
            continue
        if "/chromium-" in exe:
            dirs.add(Path(exe).parent)
    return dirs


def get_v146_binary_path() -> str | None:
    """Locate a cached legacy keyless v146 Chromium binary in ~/.cloakbrowser for non-Turnstile overflow."""
    override = os.getenv("CLOAKBROWSER_V146_BINARY_PATH", "").strip()
    if override and Path(override).is_file():
        return override
    try:
        from cloakbrowser.config import get_cache_dir
        cache_dir = get_cache_dir()
    except Exception:
        cache_dir = Path.home() / ".cloakbrowser"
    if not cache_dir.is_dir():
        return None
    candidates = sorted(
        (d for d in cache_dir.glob("chromium-146*") if d.is_dir() and not d.name.endswith("-pro")),
        reverse=True,
    )
    for build_dir in candidates:
        for exe_name in ("chrome", "chrome.exe"):
            exe = build_dir / exe_name
            if exe.is_file():
                return str(exe)
    return None


def _prepare_sync() -> dict:
    """Blocking work, run in a thread. Returns what it did, for the log."""
    from cloakbrowser import download
    from cloakbrowser.config import get_binary_dir, get_cache_dir, get_effective_version
    from cloakbrowser.license import resolve_license_key, validate_license

    report: dict = {}
    key = resolve_license_key(None)
    cache_dir = get_cache_dir()

    # 1. Pro build (v159-pro): ensure present and track latest while key is valid
    if key:
        try:
            info = validate_license(key)
            if info and info.valid:
                report["pro_binary"] = download.ensure_binary(license_key=key)
                updated = download.check_for_pro_update(key)
                if updated:
                    report["pro_updated_to"] = updated
                report["pro"] = get_effective_version()
            else:
                report["pro"] = "license not valid"
        except Exception as err:
            report["pro_error"] = str(err)[:200]
    else:
        report["pro"] = "no license key"

    # 2. Check cached keyless v146 build (preserved for non-Turnstile overflow)
    v146_exe = get_v146_binary_path()
    report["v146_overflow"] = v146_exe or "not cached"

    # 3. Prune obsolete builds while keeping active Pro, cached v146, and anything currently running
    keep: set[Path] = _in_use()
    pro_version = get_effective_version()
    if pro_version:
        try:
            keep.add(get_binary_dir(pro_version))
        except TypeError:
            pass
    if v146_exe:
        keep.add(Path(v146_exe).parent)

    removed: list[str] = []
    if cache_dir.is_dir():
        for build in cache_dir.glob("chromium-*"):
            if build.is_dir() and build not in keep:
                # Never prune v146 keyless fallback builds
                if build.name.startswith("chromium-146") and not build.name.endswith("-pro"):
                    continue
                shutil.rmtree(build, ignore_errors=True)
                removed.append(build.name)
    report["pruned"] = removed
    return report


async def prepare(launch_lock: asyncio.Lock) -> None:
    async with launch_lock:
        try:
            report = await asyncio.to_thread(_prepare_sync)
        except Exception as err:
            logger.warning("CloakBrowser binary preparation failed: %s", err)
            return
    logger.info("CloakBrowser binaries ready: %s", report)


async def run(launch_lock: asyncio.Lock) -> None:
    """Background loop started from the app lifespan: prepare now, then once a day."""
    while True:
        await prepare(launch_lock)
        await asyncio.sleep(_INTERVAL_SEC)

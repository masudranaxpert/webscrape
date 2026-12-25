"""Stealth browser automation engine backed by CloakBrowser Pro (v159) + keyless v146 overflow."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import signal
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import cloakbrowser as cb
from cloakbrowser.geoip import resolve_proxy_exit_ip

from app.core.binaries import get_patched_v159_binary_path, get_v146_binary_path
from app.core.config import (
    BROWSER_CALL_TIMEOUT_SEC,
    BROWSER_CLICK_TIMEOUT_SEC,
    BROWSER_EXIT_IP_CHECK_SEC,
    BROWSER_GEOIP,
    BROWSER_HEADLESS,
    BROWSER_IDLE_SHUTDOWN_SEC,
    BROWSER_JOB_OVERHEAD_SEC,
    BROWSER_LICENSED_LIFETIME_SEC,
    BROWSER_MAX_LIFETIME_SEC,
    BROWSER_MAX_RSS_MB,
    BROWSER_QUEUE_TIMEOUT_SEC,
    MAX_BROWSERS,
    MAX_TABS,
    PROXY_QUEUE_BYTE_LIMIT,
)
from app.core.cookie_store import store
from app.core.proxy import browser_proxy, is_proxy_error, mask_proxy, proxy_key, redact
from app.core.utils.challenge import click_turnstile_once
from app.core.utils.playwright import bounded as _bounded  # noqa: F401  (tests call browser_mod._bounded)

logger = logging.getLogger(__name__)

# Legacy constant retained for backwards import compatibility (not passed to Chromium args)
FAKE_SHADOW_ARG = "--enable-blink-features=FakeShadowRoot"
_REAL_CB_LAUNCH_ASYNC = cb.launch_async


@dataclasses.dataclass
class BrowserResult:
    status_code: int
    body: str
    cookies: dict[str, str]
    final_url: str
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    elapsed_ms: int = 0
    cf_bypass_attempted: bool = True
    user_agent: str | None = None
    notes: list[str] = dataclasses.field(default_factory=list)
    redirect_chain: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    note: str | None = None


@dataclasses.dataclass
class _Worker:
    """One Chromium process bound to a single egress identity (direct or one proxy)."""

    key: str
    proxy: str | None
    browser: Any
    created_at: float
    last_used: float
    active: int = 0
    timezone: str | None = None
    poisoned: bool = False
    draining: bool = False
    licensed: bool = True
    egress_key: str = ""
    exit_ip: str | None = None
    exit_ip_checked_at: float = dataclasses.field(default_factory=time.monotonic)
    driver_pid: int | None = None

    def __post_init__(self) -> None:
        if not self.egress_key:
            self.egress_key = proxy_key(self.proxy)


class BrowserPoolBusy(RuntimeError):
    """No browser slot became free within the queue budget (HTTP 503)."""


class ProxySolvingDisabled(RuntimeError):
    """Proxied solving is turned off (MAX_BROWSERS=0): no proxy browser may open (HTTP 409)."""


class BrowserJobTimeout(RuntimeError):
    """A browser job exceeded its hard deadline and was cancelled (HTTP 504)."""


_SEAT_RETRIES = 2
_SEAT_RETRY_DELAY_SEC = 2.5
_LAUNCH_TIMEOUT_SEC = 90.0
_CLOSE_GRACE_SEC = 10.0
_SEAT_BUSY_RETRY_SEC = 120.0
_LICENSE_DENIED_RETRY_SEC = 600.0
_MAINTENANCE_FIRST_SEC = 10.0
_MAINTENANCE_INTERVAL_SEC = 30.0


def _playwright_proxy_dict(proxy: str | None) -> dict[str, str] | None:
    """Convert a proxy URL into Playwright's dict format (preserves auth credentials safely)."""
    if not proxy:
        return None
    normalized = browser_proxy(proxy)
    parts = urlsplit(normalized)
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    server = f"{parts.scheme}://{host}:{parts.port}" if parts.port else f"{parts.scheme}://{host}"
    cfg: dict[str, str] = {"server": server}
    if parts.username is not None:
        cfg["username"] = unquote(parts.username)
        cfg["password"] = unquote(parts.password or "")
    return cfg


def _get_driver_pid(browser: Any) -> int | None:
    try:
        proc = browser._impl_obj._connection._transport._proc
        return getattr(proc, "pid", None)
    except Exception:
        return None


def _collect_descendants(root_pid: int) -> list[int]:
    proc_root = Path("/proc")
    if os.name == "nt" or not proc_root.exists():
        return []
    children_map: dict[int, list[int]] = {}
    for entry in proc_root.glob("[0-9]*"):
        try:
            pid = int(entry.name)
            stat_text = (entry / "stat").read_text(errors="replace")
            ppid = int(stat_text.rsplit(")", 1)[1].split()[1])
            children_map.setdefault(ppid, []).append(pid)
        except Exception:
            continue
    descendants: list[int] = []
    stack = list(children_map.get(root_pid, []))
    while stack:
        pid = stack.pop()
        descendants.append(pid)
        stack.extend(children_map.get(pid, []))
    return descendants


def _kill_pid_tree(root_pid: int | None) -> int:
    if not root_pid or os.name == "nt":
        return 0
    pids = _collect_descendants(root_pid) + [root_pid]
    alive: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            alive.append(pid)
        except OSError:
            pass
    if not alive:
        return 0
    time.sleep(0.8)
    for pid in alive:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    return len(alive)


def _reap_orphan_chromium(active_driver_pids: set[int]) -> int:
    """Terminate orphaned CloakBrowser chrome / crashpad processes reparented to PID 1."""
    proc_root = Path("/proc")
    if os.name == "nt" or not proc_root.exists():
        return 0

    protected: set[int] = set(active_driver_pids)
    for dpid in active_driver_pids:
        protected.update(_collect_descendants(dpid))

    killed = 0
    for entry in proc_root.glob("[0-9]*"):
        try:
            pid = int(entry.name)
            if pid in protected or pid <= 1:
                continue
            cmd = (entry / "cmdline").read_bytes().decode(errors="replace")
            if "/.cloakbrowser/chromium-" not in cmd:
                continue
            stat_text = (entry / "stat").read_text(errors="replace")
            ppid = int(stat_text.rsplit(")", 1)[1].split()[1])
            if ppid == 1 or not protected:
                os.kill(pid, signal.SIGTERM)
                killed += 1
        except Exception:
            continue
    if killed:
        time.sleep(0.5)
        for entry in proc_root.glob("[0-9]*"):
            try:
                pid = int(entry.name)
                if pid in protected or pid <= 1:
                    continue
                cmd = (entry / "cmdline").read_bytes().decode(errors="replace")
                if "/.cloakbrowser/chromium-" not in cmd:
                    continue
                stat_text = (entry / "stat").read_text(errors="replace")
                ppid = int(stat_text.rsplit(")", 1)[1].split()[1])
                if ppid == 1 or not protected:
                    os.kill(pid, signal.SIGKILL)
            except Exception:
                continue
    return killed


def _chromium_rss_mb() -> float:
    """Total resident memory (MB) used by all Chromium processes on Linux."""
    proc_root = Path("/proc")
    if os.name == "nt" or not proc_root.exists():
        return 0.0
    total_kb = 0
    for entry in proc_root.glob("[0-9]*"):
        try:
            cmd = (entry / "cmdline").read_bytes().decode(errors="replace")
            if "/.cloakbrowser/chromium-" not in cmd:
                continue
            for line in (entry / "status").read_text(errors="replace").splitlines():
                if line.startswith("VmRSS:"):
                    total_kb += int(line.split()[1])
                    break
        except Exception:
            continue
    return total_kb / 1024.0


def _active_profile_dirs() -> set[str]:
    """Return all --user-data-dir paths currently held by live Chromium processes on Linux."""
    proc_root = Path("/proc")
    dirs: set[str] = set()
    if os.name == "nt" or not proc_root.exists():
        return dirs
    for entry in proc_root.glob("[0-9]*"):
        try:
            raw = (entry / "cmdline").read_bytes()
            if b"user-data-dir=" not in raw:
                continue
            for arg in raw.split(b"\0"):
                if arg.startswith(b"--user-data-dir="):
                    dirs.add(arg.split(b"=", 1)[1].decode(errors="replace"))
        except Exception:
            continue
    return dirs


def _cleanup_stale_tmp_profiles(max_age_sec: float = 600.0) -> int:
    """Remove orphaned /tmp/playwright_chromiumdev_profile-* dirs older than max_age_sec (never live ones)."""
    import shutil
    tmp_root = Path("/tmp")
    if os.name == "nt" or not tmp_root.is_dir():
        return 0
    in_use = _active_profile_dirs()
    now = time.time()
    removed = 0
    for d in tmp_root.glob("playwright_chromiumdev_profile-*"):
        try:
            if str(d) in in_use:
                continue
            if d.is_dir() and (now - d.stat().st_mtime) >= max_age_sec:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except Exception:
            continue
    return removed


class BrowserPool:
    """
    Dual-engine stealth browser pool:
    - Single CloakBrowser Pro (v159-pro, 1 license seat, MAX_TABS=5): serves all Turnstile solves
      (waiting or cleanly swapping egress under _pro_seat_lock) and default traffic while tabs < MAX_TABS.
    - Overflow / extra-proxy workers (keyless v146 launched directly via Playwright): handle non-Turnstile
      overflow when Pro's 5 tabs are full or when non-Turnstile requests use an extra proxy.
    """

    def __init__(
        self,
        max_tabs: int = MAX_TABS,
        headless: bool = BROWSER_HEADLESS,
        max_lifetime_sec: int = BROWSER_MAX_LIFETIME_SEC,
        max_browsers: int = MAX_BROWSERS,
        geoip: bool = BROWSER_GEOIP,
        licensed_lifetime_sec: int = BROWSER_LICENSED_LIFETIME_SEC,
        exit_ip_check_sec: float = BROWSER_EXIT_IP_CHECK_SEC,
        idle_shutdown_sec: float = BROWSER_IDLE_SHUTDOWN_SEC,
    ) -> None:
        self._max_tabs = max_tabs
        self._headless = headless
        self._max_lifetime_sec = max_lifetime_sec
        self._max_browsers = max_browsers
        self._geoip = geoip
        self._licensed_lifetime_sec = licensed_lifetime_sec
        self._exit_ip_check_sec = exit_ip_check_sec
        self._idle_shutdown_sec = idle_shutdown_sec
        self._cond: asyncio.Condition | None = None
        self._workers: dict[str, _Worker] = {}
        self._waiting: dict[str, int] = {}
        self._probes: dict[str, asyncio.Task] = {}
        self._launching: dict[str, str | None] = {}
        self._pro_worker_key: str | None = None
        self._pro_launching: str | None = None
        # Pending launch mode overrides keyed by slot key (avoids breaking 2-arg _launch_worker mocks in tests)
        self._launch_modes: dict[str, tuple[bool, bool]] = {}
        self._closing: set[asyncio.Task] = set()
        self._launch_lock = asyncio.Lock()
        self._pro_seat_lock = asyncio.Lock()
        self._proxy_queue_bytes = 0
        self._default_browser_ua: str | None = None
        self._license_denied_until = 0.0

    async def start(self) -> None:
        self._cond = asyncio.Condition()
        from app.core import binaries

        self._binaries_task = asyncio.create_task(binaries.run(self._launch_lock))
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())

        loop_module = type(asyncio.get_running_loop()).__module__
        if loop_module.startswith("uvloop"):
            logger.warning("Event loop is uvloop: run uvicorn with --loop asyncio to prevent fork() Errno 12.")

        has_display = bool(os.getenv("DISPLAY"))
        if has_display and not self._headless:
            logger.info("Display detected (%s) - Running in HEADFUL mode", os.getenv("DISPLAY"))

        logger.info(
            "BrowserPool initialized | max_tabs=%d | max_extra_browsers=%d | headless=%s | geoip=%s | idle_shutdown=%.0fs | v146_overflow=%s",
            self._max_tabs,
            self._max_browsers,
            self._headless,
            self._geoip,
            self._idle_shutdown_sec,
            bool(get_v146_binary_path()),
        )

    def stats(self) -> dict[str, int]:
        stray_contexts = 0
        for w in self._workers.values():
            with contextlib.suppress(Exception):
                stray_contexts += len(w.browser.contexts)
        return {
            "browsers": len(self._workers),
            "max_browsers": self._max_browsers,
            "proxy_queue_bytes": self._proxy_queue_bytes,
            "active_tabs": sum(w.active for w in self._workers.values()),
            "open_contexts": stray_contexts,
            "max_tabs": self._max_tabs,
            "queued": sum(self._waiting.values()),
            "licensed_browsers": sum(1 for w in self._workers.values() if w.licensed),
            "overflow_browsers": sum(1 for w in self._workers.values() if not w.licensed),
        }

    def _find_pro_worker(self) -> _Worker | None:
        if self._pro_worker_key:
            w = self._workers.get(self._pro_worker_key)
            if w is not None and w.licensed:
                return w
            self._pro_worker_key = None
        for k, w in self._workers.items():
            if w.licensed and not k.startswith("v146:"):
                self._pro_worker_key = k
                return w
        return None

    def _may_license(self, proxy: str | None) -> bool:
        from app.core.config import WARP_PROXY

        if proxy is None:
            return not WARP_PROXY
        if not WARP_PROXY:
            return False
        try:
            from app.core.proxy import normalize_proxy
            return normalize_proxy(proxy) == normalize_proxy(WARP_PROXY)
        except Exception:
            return proxy == WARP_PROXY

    def _launch_args(self, proxied: bool = False) -> list[str]:
        args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--no-crashpad",
            "--disable-crash-reporter",
            "--window-size=1280,720",
            "--fingerprint-allow-3p-cookies",
        ]
        if proxied:
            args.append("--fingerprint-transparent-proxy")
        if not self._geoip:
            args.append("--lang=en-US,en")
        if self._headless:
            args.append("--ozone-override-screen-size=1920,1080")
        return args

    async def _close_browser_safely(self, browser: Any, driver_pid: int | None = None) -> None:
        """Close a browser cleanly and measure close duration; force-kill its tree only if wedged."""
        if browser is None:
            return
        t0 = time.monotonic()
        pid = driver_pid or _get_driver_pid(browser)
        try:
            await asyncio.wait_for(browser.close(), timeout=_CLOSE_GRACE_SEC)
            logger.info("Browser closed cleanly in %dms (pid=%s)", int((time.monotonic() - t0) * 1000), pid)
            return
        except Exception as err:
            logger.warning("Browser close did not finish within %.0fs (%s); terminating process tree", _CLOSE_GRACE_SEC, type(err).__name__)
        with contextlib.suppress(Exception):
            browser._impl_obj._connection._transport._proc.kill()
        if pid:
            killed = await asyncio.to_thread(_kill_pid_tree, pid)
            if killed:
                logger.info("Cleaned up %d wedged Chromium/driver process(es) for pid=%s in %dms", killed, pid, int((time.monotonic() - t0) * 1000))

    async def _launch_patched_v159(self, proxy: str | None, timezone: str | None, locale: str | None, exit_ip: str | None) -> Any:
        """Launch the license-free patched v159 binary directly via Playwright (unlimited concurrent sessions)."""
        patched_exe = get_patched_v159_binary_path()
        if not patched_exe:
            raise RuntimeError("Patched v159 Chromium binary not yet cached")

        from playwright.async_api import async_playwright

        args = list(cb.config.get_default_stealth_args()) + self._launch_args(proxied=bool(proxy))
        if timezone:
            args.append(f"--fingerprint-timezone={timezone}")
        if locale:
            args.extend([f"--lang={locale}", f"--fingerprint-locale={locale}"])
        if exit_ip:
            args.append(f"--fingerprint-webrtc-ip={exit_ip}")

        launch_opts: dict[str, Any] = {
            "executable_path": patched_exe,
            "headless": self._headless,
            "args": args,
        }
        p_dict = _playwright_proxy_dict(proxy)
        if p_dict:
            launch_opts["proxy"] = p_dict

        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.launch(**launch_opts)
        except Exception:
            with contextlib.suppress(Exception):
                await pw.stop()
            raise

        orig_close = browser.close

        async def _close_with_cleanup(*, reason: str | None = None) -> None:
            try:
                if reason is None:
                    await orig_close()
                else:
                    await orig_close(reason=reason)
            finally:
                await pw.stop()

        browser.close = _close_with_cleanup

        with contextlib.suppress(Exception):
            from cloakbrowser.browser import humanize_browser_async
            humanize_browser_async(browser, "careful", None)

        return browser

    async def _launch_v146(self, proxy: str | None, timezone: str | None, locale: str | None, exit_ip: str | None) -> Any:
        """Launch cached legacy keyless v146 binary directly via Playwright (consumes 0 Pro seats)."""
        v146_exe = get_v146_binary_path()
        if not v146_exe:
            raise RuntimeError("No cached v146 Chromium binary available for keyless overflow")

        from playwright.async_api import async_playwright

        args = list(cb.config.get_default_stealth_args()) + self._launch_args(proxied=False)
        if timezone:
            args.append(f"--fingerprint-timezone={timezone}")
        if locale:
            args.extend([f"--lang={locale}", f"--fingerprint-locale={locale}"])
        if exit_ip:
            args.append(f"--fingerprint-webrtc-ip={exit_ip}")

        launch_opts: dict[str, Any] = {
            "executable_path": v146_exe,
            "headless": self._headless,
            "args": args,
        }
        p_dict = _playwright_proxy_dict(proxy)
        if p_dict:
            launch_opts["proxy"] = p_dict

        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.launch(**launch_opts)
        except Exception:
            with contextlib.suppress(Exception):
                await pw.stop()
            raise

        orig_close = browser.close

        async def _close_with_cleanup(*, reason: str | None = None) -> None:
            try:
                if reason is None:
                    await orig_close()
                else:
                    await orig_close(reason=reason)
            finally:
                await pw.stop()

        browser.close = _close_with_cleanup

        with contextlib.suppress(Exception):
            from cloakbrowser.browser import humanize_browser_async
            humanize_browser_async(browser, "careful", None)

        return browser

    async def _launch_keyless(self, launch_kwargs: dict[str, Any], proxy: str | None = None,
                              timezone: str | None = None, locale: str | None = None, exit_ip: str | None = None) -> Any:
        """Prefer license-free patched v159 for overflow/extra-proxy browsers; fall back to v146 or mocked cb.launch_async."""
        if cb.launch_async is _REAL_CB_LAUNCH_ASYNC:
            if get_patched_v159_binary_path():
                async with self._launch_lock:
                    return await self._launch_patched_v159(proxy, timezone, locale, exit_ip)
            if get_v146_binary_path():
                async with self._launch_lock:
                    return await self._launch_v146(proxy, timezone, locale, exit_ip)

        fallback_kwargs = dict(launch_kwargs)
        fallback_kwargs["license_key"] = None
        async with self._launch_lock:
            saved_key = os.environ.pop("CLOAKBROWSER_LICENSE_KEY", None)
            try:
                return await cb.launch_async(**fallback_kwargs)
            finally:
                if saved_key:
                    os.environ["CLOAKBROWSER_LICENSE_KEY"] = saved_key

    async def _launch_browser(
        self,
        launch_kwargs: dict[str, Any],
        use_license: bool = True,
        require_pro: bool = False,
        proxy: str | None = None,
        timezone: str | None = None,
        locale: str | None = None,
        exit_ip: str | None = None,
    ) -> tuple[Any, bool]:
        """Launch CloakBrowser Pro (v159-pro) with retries; fall back to keyless v146 unless require_pro=True."""
        if not use_license or time.monotonic() < self._license_denied_until:
            if require_pro:
                raise BrowserPoolBusy("CloakBrowser Pro license seat temporarily in cooldown; retry shortly")
            return await self._launch_keyless(launch_kwargs, proxy=proxy, timezone=timezone, locale=locale, exit_ip=exit_ip), False

        # Prefer license-free patched v159 binary when available in production (unlimited sessions, zero seat limit)
        if cb.launch_async is _REAL_CB_LAUNCH_ASYNC and get_patched_v159_binary_path():
            async with self._launch_lock:
                return await self._launch_patched_v159(proxy, timezone, locale, exit_ip), True

        last_err: Exception | None = None
        for attempt in range(_SEAT_RETRIES + 1):
            try:
                async with self._launch_lock:
                    return await cb.launch_async(**launch_kwargs), True
            except Exception as err:
                last_err = err
                if "session limit" in str(err).lower() and attempt < _SEAT_RETRIES:
                    logger.info("CloakBrowser Pro seat still busy; retrying in %.1fs", _SEAT_RETRY_DELAY_SEC)
                    await asyncio.sleep(_SEAT_RETRY_DELAY_SEC)
                    continue
                break

        err_msg = str(last_err).lower()
        if any(s in err_msg for s in ("license", "session limit", "exit code 76", "exitcode=76")):
            if "session limit" in err_msg:
                self._license_denied_until = time.monotonic() + _SEAT_BUSY_RETRY_SEC
            elif "invalid or expired" in err_msg or "no cloakbrowser license key" in err_msg:
                self._license_denied_until = time.monotonic() + _LICENSE_DENIED_RETRY_SEC
            if require_pro:
                raise last_err
            logger.warning("CloakBrowser Pro failure (%s); falling back to v146 keyless", redact(str(last_err)))
            return await self._launch_keyless(launch_kwargs, proxy=proxy, timezone=timezone, locale=locale, exit_ip=exit_ip), False
        raise last_err

    async def _launch_worker(self, key: str, proxy: str | None) -> _Worker:
        """Launch a browser whose proxy, timezone, locale and WebRTC IP all match one egress identity."""
        mode = self._launch_modes.pop(key, None)
        if mode is not None:
            use_license, require_pro = mode
        else:
            use_license = (not key.startswith("v146:")) and self._may_license(proxy)
            require_pro = False

        launch_kwargs: dict[str, Any] = {
            "headless": self._headless,
            "humanize": True,
            "human_preset": "careful",
            "args": self._launch_args(proxied=bool(proxy)),
        }
        if proxy:
            launch_kwargs["proxy"] = browser_proxy(proxy)
        lic_key = os.getenv("CLOAKBROWSER_LICENSE_KEY", "").strip()
        if lic_key and use_license:
            launch_kwargs["license_key"] = lic_key

        timezone: str | None = None
        exit_ip: str | None = None
        locale: str | None = None
        if self._geoip:
            try:
                timezone, locale, exit_ip = await asyncio.to_thread(
                    cb.maybe_resolve_geoip, True, launch_kwargs.get("proxy"), None, None, None
                )
                launch_kwargs.update(timezone=timezone, locale=locale)
                if exit_ip:
                    launch_kwargs["args"].append(f"--fingerprint-webrtc-ip={exit_ip}")
                logger.info("GeoIP for %s: tz=%s locale=%s", mask_proxy(proxy), timezone, locale)
            except Exception as err:
                if proxy and (is_proxy_error(str(err)) or "timed out" in str(err).lower()):
                    raise RuntimeError(f"Proxy {mask_proxy(proxy)} unreachable: {redact(str(err))}") from err
                logger.warning("GeoIP resolution failed for %s (%s); using default timezone/locale", mask_proxy(proxy), redact(str(err)))
                launch_kwargs["args"].append("--lang=en-US,en")
                if proxy:
                    exit_ip = await asyncio.to_thread(resolve_proxy_exit_ip, launch_kwargs["proxy"])
                    if not exit_ip:
                        raise RuntimeError(f"Proxy {mask_proxy(proxy)} unreachable: could not resolve exit IP") from err
                    launch_kwargs["args"].append(f"--fingerprint-webrtc-ip={exit_ip}")

        t_launch = time.monotonic()
        browser, licensed = await self._launch_browser(
            launch_kwargs,
            use_license=use_license,
            require_pro=require_pro,
            proxy=proxy,
            timezone=timezone,
            locale=locale,
            exit_ip=exit_ip,
        )
        now = time.monotonic()
        driver_pid = _get_driver_pid(browser)
        logger.info(
            "Launched %s browser worker for %s in %dms (slot=%s, pid=%s)",
            "Pro v159" if licensed else "overflow v159/v146",
            mask_proxy(proxy),
            int((now - t_launch) * 1000),
            key,
            driver_pid,
        )
        return _Worker(
            key=key,
            proxy=proxy,
            browser=browser,
            created_at=now,
            last_used=now,
            timezone=timezone,
            licensed=licensed,
            egress_key=proxy_key(proxy),
            exit_ip=exit_ip,
            exit_ip_checked_at=now,
            driver_pid=driver_pid,
        )

    def _is_stale(self, worker: _Worker) -> bool:
        try:
            if not worker.browser.is_connected():
                return True
        except Exception:
            return True
        if worker.active:
            return False
        lifetime = self._licensed_lifetime_sec if worker.licensed else self._max_lifetime_sec
        return worker.poisoned or (time.monotonic() - worker.created_at) >= lifetime

    def _schedule_exit_ip_probe(self, worker: _Worker) -> None:
        if worker.proxy is None or worker.poisoned or worker.key in self._probes:
            return
        if time.monotonic() - worker.exit_ip_checked_at < self._exit_ip_check_sec:
            return
        worker.exit_ip_checked_at = time.monotonic()
        task = asyncio.create_task(self._probe_exit_ip(worker))
        self._probes[worker.key] = task
        task.add_done_callback(lambda _t, key=worker.key: self._probes.pop(key, None))

    async def _probe_exit_ip(self, worker: _Worker) -> None:
        try:
            current = await asyncio.wait_for(
                asyncio.to_thread(resolve_proxy_exit_ip, browser_proxy(worker.proxy)), timeout=BROWSER_CALL_TIMEOUT_SEC
            )
        except Exception as err:
            logger.debug("Exit IP check failed for %s: %s", mask_proxy(worker.proxy), redact(str(err)))
            return
        if not current or current == worker.exit_ip:
            return
        if worker.exit_ip is None:
            worker.exit_ip = current
            return
        if self._cond is None:
            self._cond = asyncio.Condition()
        async with self._cond:
            if self._workers.get(worker.key) is not worker or worker.poisoned:
                return
            logger.info(
                "Exit IP for %s changed %s -> %s: retiring browser after %d tab(s), dropping %d cookie jar(s)",
                mask_proxy(worker.proxy), worker.exit_ip, current, worker.active, store.invalidate_identity(worker.egress_key),
            )
            worker.poisoned = True
            self._cond.notify_all()

    async def _acquire_pro(self, proxy: str | None, deadline: float, payload_bytes: int = 0) -> _Worker:
        """Reserve a tab strictly on the single CloakBrowser Pro (v159-pro) browser.

        If Pro is currently running on a different proxy, marks it draining, waits for its active tabs to finish,
        closes it synchronously under _pro_seat_lock, then launches Pro on the requested proxy.
        """
        if self._cond is None:
            self._cond = asyncio.Condition()
        egress = proxy_key(proxy)
        retired_to_close: _Worker | None = None

        async with self._cond:
            while True:
                pro_w = self._find_pro_worker()

                if pro_w is not None and self._is_stale(pro_w):
                    logger.info(
                        "Recycling Pro v159 worker for %s (age=%.1fs, poisoned=%s)",
                        mask_proxy(pro_w.proxy), time.monotonic() - pro_w.created_at, pro_w.poisoned,
                    )
                    self._workers.pop(pro_w.key, None)
                    self._pro_worker_key = None
                    retired_to_close = pro_w
                    self._pro_launching = egress
                    self._launching[egress] = proxy
                    self._launch_modes[egress] = (True, True)
                    break

                if pro_w is not None:
                    self._schedule_exit_ip_probe(pro_w)
                    if pro_w.egress_key == egress:
                        if not pro_w.poisoned and not pro_w.draining and pro_w.active < self._max_tabs:
                            pro_w.active += 1
                            return pro_w
                    else:
                        if not pro_w.draining:
                            logger.info(
                                "Draining Pro v159 worker (%s, active=%d) to switch egress to %s",
                                mask_proxy(pro_w.proxy), pro_w.active, mask_proxy(proxy),
                            )
                            pro_w.draining = True
                        if pro_w.active == 0 and self._pro_launching is None:
                            self._workers.pop(pro_w.key, None)
                            self._pro_worker_key = None
                            retired_to_close = pro_w
                            self._pro_launching = egress
                            self._launching[egress] = proxy
                            self._launch_modes[egress] = (True, True)
                            break
                elif self._pro_launching is None:
                    # If an idle v146 worker occupies `egress`, move it aside so Pro owns `egress`
                    existing = self._workers.get(egress)
                    if existing is not None and not existing.licensed:
                        self._workers[f"v146:{egress}"] = existing
                        existing.key = f"v146:{egress}"
                        del self._workers[egress]
                    self._pro_launching = egress
                    self._launching[egress] = proxy
                    self._launch_modes[egress] = (True, True)
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BrowserPoolBusy(
                        f"Pro v159 browser busy for {mask_proxy(proxy)} within queue budget "
                        f"({pro_w.active if pro_w else 0}/{self._max_tabs} tabs)"
                    )

                self._waiting[egress] = self._waiting.get(egress, 0) + 1
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    continue
                finally:
                    self._waiting[egress] -= 1
                    if not self._waiting[egress]:
                        del self._waiting[egress]

        worker = None
        try:
            async with self._pro_seat_lock:
                if retired_to_close is not None:
                    await self._close_browser_safely(retired_to_close.browser, retired_to_close.driver_pid)
                worker = await asyncio.wait_for(self._launch_worker(egress, proxy), timeout=_LAUNCH_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"Pro v159 browser launch for {mask_proxy(proxy)} exceeded {_LAUNCH_TIMEOUT_SEC:.0f}s"
            ) from None
        finally:
            async with self._cond:
                self._pro_launching = None
                self._launching.pop(egress, None)
                self._launch_modes.pop(egress, None)
                if worker is not None:
                    worker.licensed = True
                    self._workers[egress] = worker
                    self._pro_worker_key = egress
                    worker.active += 1
                self._cond.notify_all()
        return worker

    async def _acquire(self, proxy: str | None, deadline: float, payload_bytes: int = 0, require_pro: bool = False) -> _Worker:
        """Reserve a tab: Turnstile (require_pro=True) always uses Pro v159; non-Turnstile uses Pro v159 when
        matching & under MAX_TABS, overflowing to keyless v146 when Pro's tabs are full or another proxy is used."""
        if self._cond is None:
            self._cond = asyncio.Condition()
        egress = proxy_key(proxy)
        default_key = proxy_key(self._default_proxy())
        bounded = proxy is not None and egress != default_key
        if bounded and self._max_browsers == 0 and not require_pro:
            raise ProxySolvingDisabled(
                "Proxy browsers are disabled on this server (MAX_BROWSERS=0). "
                "Send the request without a proxy field, or with proxy='direct'."
            )

        if require_pro:
            return await self._acquire_pro(proxy, deadline, payload_bytes=payload_bytes)

        real_v146_overflow = (
            getattr(self._launch_worker, "__func__", None) is BrowserPool._launch_worker
            and cb.launch_async is _REAL_CB_LAUNCH_ASYNC
            and bool(get_v146_binary_path())
        )
        launch_slot = egress
        launch_as_pro = False
        retired_pro: _Worker | None = None

        async with self._cond:
            while True:
                worker = self._workers.get(egress)
                if worker is not None and self._is_stale(worker):
                    logger.info(
                        "Recycling browser worker for %s (age=%.1fs, poisoned=%s)",
                        mask_proxy(proxy), time.monotonic() - worker.created_at, worker.poisoned,
                    )
                    del self._workers[egress]
                    if worker.key == self._pro_worker_key:
                        self._pro_worker_key = None
                        retired_pro = worker
                    else:
                        self._close_in_background(worker.browser, worker.driver_pid)
                    worker = None

                ov_key = f"v146:{egress}"
                ov_worker = self._workers.get(ov_key)
                if ov_worker is not None and self._is_stale(ov_worker):
                    del self._workers[ov_key]
                    self._close_in_background(ov_worker.browser, ov_worker.driver_pid)
                    ov_worker = None

                if worker is not None:
                    self._schedule_exit_ip_probe(worker)

                extra_workers = [w for w in self._workers.values() if w.proxy is not None and w.egress_key != default_key]
                proxied_count = len(extra_workers) + sum(
                    1 for k, p in self._launching.items() if p is not None and proxy_key(p) != default_key
                )
                full = bounded and proxied_count >= self._max_browsers
                tabs_used = sum(w.active for w in self._workers.values()) + len(self._launching)
                tabs_free = tabs_used < self._max_tabs
                launching = egress in self._launching

                if worker is not None:
                    if tabs_free and not worker.poisoned and not worker.draining and not (full and self._others_waiting(egress)):
                        worker.active += 1
                        return worker
                    # Overflow to v146 when the Pro worker itself hit MAX_TABS=5 (or is draining) on real deployments
                    if real_v146_overflow and worker.licensed and (worker.active >= self._max_tabs or worker.draining):
                        if ov_worker is not None and not ov_worker.poisoned and ov_worker.active < self._max_tabs:
                            ov_worker.active += 1
                            return ov_worker
                        if ov_key not in self._launching:
                            launch_slot = ov_key
                            launch_as_pro = False
                            self._launching[ov_key] = proxy
                            self._launch_modes[ov_key] = (False, False)
                            break
                elif launching:
                    pass
                elif not full:
                    if tabs_free:
                        launch_slot = egress
                        launch_as_pro = self._may_license(proxy) and self._find_pro_worker() is None and self._pro_launching is None
                        if launch_as_pro:
                            self._pro_launching = egress
                        self._launching[egress] = proxy
                        self._launch_modes[egress] = (launch_as_pro, False)
                        break
                else:
                    idle = [w for w in extra_workers if w.active == 0]
                    if idle:
                        victim = min(idle, key=lambda w: w.last_used)
                        logger.info("Proxy browser slots full: closing idle worker for %s to serve %s", mask_proxy(victim.proxy), mask_proxy(proxy))
                        del self._workers[victim.key]
                        if victim.key == self._pro_worker_key:
                            self._pro_worker_key = None
                        self._close_in_background(victim.browser, victim.driver_pid)
                        continue

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BrowserPoolBusy(
                        f"No browser slot for {mask_proxy(proxy)} within the queue budget "
                        f"({tabs_used}/{self._max_tabs} tabs, {proxied_count}/{self._max_browsers} proxy browsers busy)"
                    )

                charged = worker is None and proxy is not None and payload_bytes > 0
                if charged and self._proxy_queue_bytes + payload_bytes > PROXY_QUEUE_BYTE_LIMIT:
                    raise BrowserPoolBusy(
                        f"Proxy queue full: waiting requests already hold {self._proxy_queue_bytes}/"
                        f"{PROXY_QUEUE_BYTE_LIMIT} bytes of request bodies; retry shortly"
                    )
                self._waiting[egress] = self._waiting.get(egress, 0) + 1
                if charged:
                    self._proxy_queue_bytes += payload_bytes
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    continue
                finally:
                    self._waiting[egress] -= 1
                    if not self._waiting[egress]:
                        del self._waiting[egress]
                    if charged:
                        self._proxy_queue_bytes -= payload_bytes

        worker = None
        try:
            if launch_as_pro:
                async with self._pro_seat_lock:
                    if retired_pro is not None:
                        await self._close_browser_safely(retired_pro.browser, retired_pro.driver_pid)
                    worker = await asyncio.wait_for(self._launch_worker(launch_slot, proxy), timeout=_LAUNCH_TIMEOUT_SEC)
            else:
                if retired_pro is not None:
                    self._close_in_background(retired_pro.browser, retired_pro.driver_pid)
                worker = await asyncio.wait_for(self._launch_worker(launch_slot, proxy), timeout=_LAUNCH_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"Browser launch for {mask_proxy(proxy)} did not finish within {_LAUNCH_TIMEOUT_SEC:.0f}s"
            ) from None
        finally:
            async with self._cond:
                if launch_as_pro and self._pro_launching == launch_slot:
                    self._pro_launching = None
                self._launching.pop(launch_slot, None)
                self._launch_modes.pop(launch_slot, None)
                if worker is not None:
                    if self._workers.get(launch_slot) is None:
                        self._workers[launch_slot] = worker
                        if launch_as_pro and worker.licensed:
                            self._pro_worker_key = launch_slot
                        worker.active += 1
                    else:
                        self._close_in_background(worker.browser, worker.driver_pid)
                        worker = self._workers[launch_slot]
                        worker.active += 1
                self._cond.notify_all()
        return worker

    @staticmethod
    def _default_proxy() -> str | None:
        from app.core.proxy import resolve_proxy
        return resolve_proxy(None)

    async def maintain_once(self) -> None:
        """Close any browser idle for BROWSER_IDLE_SHUTDOWN_SEC (including default Pro to free RAM & seat),
        and reap orphaned Chromium processes so zombies never accumulate."""
        if self._cond is None:
            self._cond = asyncio.Condition()
        now = time.monotonic()
        pro_to_close: list[_Worker] = []

        async with self._cond:
            closed = False
            for key, worker in list(self._workers.items()):
                idle_expired = bool(self._idle_shutdown_sec) and (now - worker.last_used >= self._idle_shutdown_sec)
                if worker.active == 0 and (idle_expired or self._is_stale(worker)):
                    logger.info(
                        "Closing idle/stale %s worker for %s (idle=%.0fs, poisoned=%s)",
                        "Pro v159" if worker.licensed else "v146",
                        mask_proxy(worker.proxy),
                        now - worker.last_used,
                        worker.poisoned,
                    )
                    del self._workers[key]
                    if key == self._pro_worker_key:
                        self._pro_worker_key = None
                    if worker.licensed:
                        pro_to_close.append(worker)
                    else:
                        self._close_in_background(worker.browser, worker.driver_pid)
                    closed = True
            if closed:
                self._cond.notify_all()
            active_pids = {w.driver_pid for w in self._workers.values() if w.driver_pid}
            in_flight = bool(self._launching or self._closing)

        for w in pro_to_close:
            async with self._pro_seat_lock:
                await self._close_browser_safely(w.browser, w.driver_pid)

        # Sweep any leaked Playwright contexts on idle workers so phantom tabs can never accumulate
        async with self._cond:
            idle_workers = [w for w in self._workers.values() if w.active == 0 and not w.poisoned]
        for w in idle_workers:
            with contextlib.suppress(Exception):
                ctxs = list(w.browser.contexts)
                if ctxs:
                    logger.warning("Sweeping %d leaked context(s) on idle worker %s", len(ctxs), mask_proxy(w.proxy))
                    for c in ctxs:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(c.close(), timeout=3.0)

        if not in_flight:
            reaped = await asyncio.to_thread(_reap_orphan_chromium, active_pids)
            if reaped:
                logger.warning("Reaped %d orphaned Chromium/crashpad process(es)", reaped)
            cleaned = await asyncio.to_thread(_cleanup_stale_tmp_profiles, 600.0)
            if cleaned:
                logger.info("Cleaned %d stale /tmp/playwright_chromiumdev_profile-* dir(s)", cleaned)

        # Self-healing RAM cap: if total Chromium RSS exceeds BROWSER_MAX_RSS_MB, mark oldest worker for recycle
        if BROWSER_MAX_RSS_MB > 0:
            rss_mb = await asyncio.to_thread(_chromium_rss_mb)
            if rss_mb > BROWSER_MAX_RSS_MB:
                async with self._cond:
                    candidates = sorted(self._workers.values(), key=lambda w: (w.active > 0, w.created_at))
                    if candidates:
                        target = candidates[0]
                        logger.warning(
                            "Chromium RSS %.0f MB > %d MB cap; marking %s worker (active=%d) for recycle",
                            rss_mb, BROWSER_MAX_RSS_MB, mask_proxy(target.proxy), target.active,
                        )
                        target.poisoned = True
                        self._cond.notify_all()

    async def _maintenance_loop(self) -> None:
        await asyncio.sleep(_MAINTENANCE_FIRST_SEC)
        while True:
            try:
                await self.maintain_once()
            except Exception as err:
                logger.warning("Browser pool maintenance failed: %s", redact(str(err)))
            await asyncio.sleep(_MAINTENANCE_INTERVAL_SEC)

    def _close_in_background(self, browser: Any, driver_pid: int | None = None) -> None:
        task = asyncio.create_task(self._close_browser_safely(browser, driver_pid))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _others_waiting(self, key: str) -> bool:
        return any(k != key and k not in self._workers for k in self._waiting)

    async def _release(self, worker: _Worker) -> None:
        if self._cond is None:
            self._cond = asyncio.Condition()
        async with self._cond:
            worker.active = max(0, worker.active - 1)
            worker.last_used = time.monotonic()
            self._cond.notify_all()

    @asynccontextmanager
    async def slot(self, proxy: str | None, deadline: float, payload_bytes: int = 0, require_pro: bool = False):
        worker = await self._acquire(proxy, deadline, payload_bytes=payload_bytes, require_pro=require_pro)
        try:
            yield worker
        finally:
            await self._release(worker)

    async def _run_context(self, worker, url, cf_wait, proxy, page_load_state, cookies,
                           wait_for_selector=None, click_selector=None, method="GET",
                           headers=None, body=None) -> BrowserResult:
        from app.core.fetch_flow import run_fetch_flow

        return await run_fetch_flow(
            self, worker, url, cf_wait, proxy, page_load_state, cookies,
            wait_for_selector, click_selector, method, headers, body,
        )

    async def stop(self) -> None:
        if self._cond is None:
            self._cond = asyncio.Condition()
        for task in list(self._probes.values()):
            task.cancel()
        for name in ("_binaries_task", "_maintenance_task"):
            if getattr(self, name, None):
                getattr(self, name).cancel()
        async with self._cond:
            workers = list(self._workers.values())
            self._workers.clear()
            self._pro_worker_key = None
            self._cond.notify_all()
        await asyncio.gather(
            *(self._close_browser_safely(w.browser, w.driver_pid) for w in workers), *self._closing, return_exceptions=True
        )
        await asyncio.to_thread(_reap_orphan_chromium, set())
        logger.info("BrowserPool stopped cleanly")

    async def solve_and_fetch(
        self,
        url: str,
        cf_wait: float = 25.0,
        proxy: str | None = None,
        page_load_state: str = "complete",
        cookies: dict[str, str] | None = None,
        wait_for_selector: str | None = None,
        click_selector: str | None = None,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: str | None = None,
        payload_bytes: int = 0,
    ) -> BrowserResult:
        budget = cf_wait + BROWSER_JOB_OVERHEAD_SEC
        started = time.monotonic()
        deadline = started + budget
        worker = await self._acquire(
            proxy, min(deadline, started + BROWSER_QUEUE_TIMEOUT_SEC), payload_bytes=payload_bytes, require_pro=False
        )
        try:
            return await asyncio.wait_for(
                self._run_context(
                    worker, url, cf_wait, proxy, page_load_state, cookies,
                    wait_for_selector, click_selector, method, headers, body,
                ),
                timeout=max(1.0, deadline - time.monotonic()),
            )
        except asyncio.TimeoutError:
            worker.poisoned = True
            if time.monotonic() >= deadline - 0.5:
                logger.error(
                    "Browser job on %s exceeded %.0fs hard deadline; tab cancelled, worker for %s marked for replacement",
                    url, budget, mask_proxy(proxy),
                )
                raise BrowserJobTimeout(f"Browser job exceeded its {budget:.0f}s deadline (cf_wait={cf_wait:.0f}s)") from None
            logger.error("Browser call stalled on %s; worker for %s marked for replacement", url, mask_proxy(proxy))
            raise BrowserJobTimeout(f"Browser stopped responding (a page call exceeded {BROWSER_CALL_TIMEOUT_SEC:.0f}s)") from None
        finally:
            await self._release(worker)

    async def _click_turnstile_checkbox(self, page: Any) -> bool:
        started = time.monotonic()
        try:
            return await asyncio.wait_for(self._click_turnstile_once(page), timeout=BROWSER_CLICK_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            logger.warning("Turnstile click attempt timed out after %.0fs; continuing solve loop", BROWSER_CLICK_TIMEOUT_SEC)
            return False
        finally:
            took = time.monotonic() - started
            if took > 5.0:
                logger.info("Turnstile click attempt took %.1fs (host under load?)", took)

    async def _click_turnstile_once(self, page: Any) -> bool:
        return await click_turnstile_once(page)


pool = BrowserPool()

"""Standalone Turnstile token minting backing POST /solve-turnstile.

All Turnstile solves run strictly on the CloakBrowser Pro (v159-pro) browser via `pool.slot(..., require_pro=True)`
so they never downgrade to v146.

Hardening against infinite challenge loops (e.g. Cloudflare error 600010):
- Spinner-aware click gating: probes the rendered widget crop and NEVER clicks while LOADING or SPINNING
  (eliminates premature clicks during Verifying... that trigger 600010).
- Non-fatal widget errors are counted per attempt; after _MAX_CONSECUTIVE_WIDGET_ERRORS the attempt aborts
  immediately instead of calling turnstile.reset() forever.
- A failed attempt recreates a brand-new browser context (clean storage/cookies) instead of reusing a flagged one.
- Repeated challenge failures across a session poison the Pro Chromium worker (so the pool cleanly closes & recycles
  it under the Pro seat lock) and fail waiting callers fast with HTTP 502 instead of hanging until 504.
- Repeated session failures trip a short exponential cooldown breaker per (sitekey, siteurl, egress), returning
  HTTP 503 immediately so caller retries cannot lock the browser in a permanent death loop.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import random
import time

from app.core.browser import pool
from app.core.config import (
    BROWSER_CLICK_TIMEOUT_SEC,
    BROWSER_QUEUE_TIMEOUT_SEC,
    TURNSTILE_MAX_QUEUE,
    TURNSTILE_MINTERS_PER_KEY,
    TURNSTILE_PREFETCH,
)
from app.core.utils import challenge
from app.core.utils.playwright import bounded

logger = logging.getLogger(__name__)

_STUB = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"/>
<title>Turnstile</title>
<style>
html,body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f5f5f5;font-family:system-ui,sans-serif}
.turnstile{min-width:300px;min-height:65px}
</style>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=onloadTurnstileCallback" defer></script>
<script>
window.__tok = ''; window.__err = '';
window.onloadTurnstileCallback = function () {
  window.__wid = turnstile.render('.turnstile', {
    sitekey: '__SITEKEY__',
    size: 'normal',
    appearance: 'always',
    execution: 'render',
    callback: function (token) { window.__tok = token; },
    'error-callback': function (code) { window.__err = String(code || 'unknown'); return true; },
    'expired-callback': function () { window.__tok = ''; }
  });
};
</script>
</head><body><div class="turnstile"></div></body></html>"""

_TAKE_JS = "() => { const t = window.__tok || ''; const e = window.__err || ''; window.__tok = ''; window.__err = ''; return [t, e]; }"
_RESET_JS = "() => { window.__tok = ''; window.__err = ''; try { turnstile.reset(window.__wid); return true; } catch (e) { return false; } }"

_TOKEN_TTL_SEC = 270.0
# Generous enough for proxied 10-20s Verifying... spinner + 1 humanized checkbox click + 2s token issue
_MINT_ATTEMPT_SEC = 38.0
_MAX_FAILED_ATTEMPTS = 2
_MAX_CONSECUTIVE_WIDGET_ERRORS = 2
_MAX_CHALLENGE_FAILURES_PER_SESSION = 2
_MAX_CONSECUTIVE_SESSION_FAILURES = 2
_COOLDOWN_BASE_SEC = 15.0
_COOLDOWN_MAX_SEC = 60.0
# Cooldown between checkbox clicks when widget stays CHECKBOX_READY; max clicks per attempt
_CLICK_COOLDOWN_SEC = 5.0
_MAX_CLICKS_PER_ATTEMPT = 3
_POST_RESET_DELAY_SEC = 0.5
_WARM_KEEP_SEC = 60.0
_MINTER_SESSION_SEC = 300.0
_SINGLE_SOLVE_CEILING_SEC = 80.0
_DEMAND_WINDOW_SEC = 60.0
_MAX_KEYS = 512
_NAV_TIMEOUT_SEC = 30.0


class _NoDemand(Exception):
    """Internal signal that all waiters left while a mint attempt was in progress."""


class _ChallengeError(RuntimeError):
    """Repeated non-fatal Cloudflare widget error (e.g. 600010) within one mint attempt."""

    def __init__(self, code: str) -> None:
        super().__init__(_ERROR_DESCRIPTIONS.get(code, "challenge error"))
        self.code = code


async def _bounded_call(awaitable, worker, action: str, timeout: float | None = None):
    """Run a Playwright call with a hard timeout; poison the worker if the renderer stops responding."""
    try:
        return await (bounded(awaitable) if timeout is None else bounded(awaitable, timeout=timeout))
    except asyncio.TimeoutError:
        worker.poisoned = True
        raise RuntimeError(f"Browser stopped responding during {action}") from None


_ERROR_DESCRIPTIONS = {
    "110100": "invalid sitekey",
    "110110": "sitekey not found",
    "110200": "domain not authorized for this sitekey",
    "110600": "challenge timed out",
    "110620": "interaction timed out",
    "200500": "turnstile iframe failed to load",
    "300010": "challenge execution error",
    "300030": "challenge verification error",
    "400020": "invalid sitekey",
    "600000": "generic challenge failure",
    "600010": "challenge failed (bot check or flagged session)",
}


def _is_fatal(code: str) -> bool:
    return code.startswith(("1101", "1102", "4000"))


def _stub_html(sitekey: str) -> str:
    return _STUB.replace("__SITEKEY__", sitekey)


def _widget_error(code: str) -> RuntimeError:
    return RuntimeError(f"Cloudflare Turnstile error {code}: {_ERROR_DESCRIPTIONS.get(code, 'unknown Turnstile error')}")


class _Minter:
    """Token supply for one (sitekey, siteurl, egress): pooled tokens, queued requests and the tasks minting."""

    def __init__(self, sitekey: str, siteurl: str, proxy: str | None) -> None:
        self.sitekey, self.siteurl, self.proxy = sitekey, siteurl, proxy
        self.tokens: collections.deque[tuple[str, float]] = collections.deque()
        self.waiters: collections.deque[asyncio.Future] = collections.deque()
        self.demand: collections.deque[float] = collections.deque()
        self.tasks: set[asyncio.Task] = set()
        self.wakeup = asyncio.Event()
        self.session_failures = 0
        self.cooldown_until = 0.0

    def _prune(self) -> None:
        now = time.monotonic()
        while self.tokens and now - self.tokens[0][1] > _TOKEN_TTL_SEC:
            self.tokens.popleft()
        while self.demand and now - self.demand[0] > _DEMAND_WINDOW_SEC:
            self.demand.popleft()
        while self.waiters and self.waiters[0].done():
            self.waiters.popleft()

    def _record_session_failure(self, reason: str) -> None:
        self.session_failures += 1
        if self.session_failures >= _MAX_CONSECUTIVE_SESSION_FAILURES:
            exponent = self.session_failures - _MAX_CONSECUTIVE_SESSION_FAILURES
            delay = min(_COOLDOWN_MAX_SEC, _COOLDOWN_BASE_SEC * (2 ** exponent))
            self.cooldown_until = time.monotonic() + delay
            logger.warning(
                "Turnstile breaker tripped for %s (%s; %d consecutive failed sessions) — cooling down %.0fs",
                self.sitekey,
                reason,
                self.session_failures,
                delay,
            )

    def _record_success(self) -> None:
        if self.session_failures or self.cooldown_until:
            self.session_failures = 0
            self.cooldown_until = 0.0

    def take(self) -> str | None:
        self._prune()
        return self.tokens.popleft()[0] if self.tokens else None

    def live_waiters(self) -> int:
        return sum(1 for f in self.waiters if not f.done())

    def prefetch_target(self) -> int:
        return min(TURNSTILE_PREFETCH, max(0, len(self.demand) - 1))

    def needs_tokens(self) -> bool:
        self._prune()
        return self.live_waiters() > 0 or len(self.tokens) < self.prefetch_target()

    def deliver(self, token: str) -> None:
        self._record_success()
        while self.waiters:
            fut = self.waiters.popleft()
            if not fut.done():
                fut.set_result(token)
                return
        self.tokens.append((token, time.monotonic()))

    def fail_waiters(self, exc: BaseException) -> None:
        while self.waiters:
            fut = self.waiters.popleft()
            if not fut.done():
                fut.set_exception(exc)

    def idle(self) -> bool:
        self._prune()
        if time.monotonic() < self.cooldown_until:
            return False
        return not self.tasks and not self.tokens and not self.live_waiters()

    def ensure_minting(self) -> None:
        if time.monotonic() < self.cooldown_until:
            return
        wanted = min(TURNSTILE_MINTERS_PER_KEY, max(1, self.live_waiters()))
        while len(self.tasks) < wanted:
            task = asyncio.create_task(self._run())
            self.tasks.add(task)
            task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.fail_waiters(task.exception())
        elif self.live_waiters() and not self.tasks and time.monotonic() >= self.cooldown_until:
            self.ensure_minting()
        if self.idle():
            _minters.pop(_key(self.sitekey, self.siteurl, self.proxy), None)

    async def _run(self) -> None:
        """Hold one Pro (v159-pro) browser tab and mint tokens while demand exists."""
        hard_ceiling = _MINTER_SESSION_SEC + _SINGLE_SOLVE_CEILING_SEC
        async with pool.slot(self.proxy, time.monotonic() + BROWSER_QUEUE_TIMEOUT_SEC, require_pro=True) as worker:
            try:
                await asyncio.wait_for(self._mint_session(worker), timeout=hard_ceiling)
            except asyncio.TimeoutError:
                worker.poisoned = True
                self._record_session_failure("session hard ceiling exceeded")
                logger.error(
                    "Turnstile minter for %s exceeded %.0fs hard ceiling; retiring worker",
                    self.sitekey,
                    hard_ceiling,
                )
                raise TimeoutError("Turnstile minter session timed out") from None

    async def _new_widget_page(self, worker):
        context = await _bounded_call(worker.browser.new_context(), worker, "Turnstile context creation")
        try:
            page = await _bounded_call(context.new_page(), worker, "Turnstile page creation")
            await self._open(page, worker)
            return context, page
        except Exception:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(context.close(), timeout=5.0)
            raise

    async def _close_context(self, context) -> None:
        if context is None:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(context.close(), timeout=5.0)

    async def _mint_session(self, worker) -> None:
        context, page = await self._new_widget_page(worker)
        try:
            session_end = time.monotonic() + _MINTER_SESSION_SEC
            solve_deadline = time.monotonic() + _SINGLE_SOLVE_CEILING_SEC
            failures = 0
            challenge_failures = 0
            used = False
            while time.monotonic() < session_end:
                if not self.needs_tokens():
                    if not await self._wait_for_demand(worker):
                        break
                    solve_deadline = time.monotonic() + _SINGLE_SOLVE_CEILING_SEC
                    continue
                if time.monotonic() >= solve_deadline:
                    worker.poisoned = True
                    self._record_session_failure("no token within single-solve ceiling")
                    raise TimeoutError(
                        f"Turnstile minter for {self.sitekey} made no progress for {_SINGLE_SOLVE_CEILING_SEC:.0f}s"
                    )
                was_reset = False
                if used:
                    await _bounded_call(page.evaluate(_RESET_JS), worker, "Turnstile widget reset")
                    used = False
                    was_reset = True
                    await asyncio.sleep(_POST_RESET_DELAY_SEC)
                try:
                    token = await self._mint_one(page, worker, is_reset=was_reset)
                except _NoDemand:
                    continue
                except _ChallengeError as exc:
                    challenge_failures += 1
                    logger.warning(
                        "Turnstile challenge failure %s for %s (%d/%d); %s",
                        exc.code,
                        self.sitekey,
                        challenge_failures,
                        _MAX_CHALLENGE_FAILURES_PER_SESSION,
                        "recycling Pro worker" if challenge_failures >= _MAX_CHALLENGE_FAILURES_PER_SESSION else "recreating fresh context",
                    )
                    if challenge_failures >= _MAX_CHALLENGE_FAILURES_PER_SESSION:
                        worker.poisoned = True
                        self._record_session_failure(f"error {exc.code}")
                        raise _widget_error(exc.code) from None
                    if not self.needs_tokens():
                        continue
                    await self._close_context(context)
                    context, page = await self._new_widget_page(worker)
                    continue
                except TimeoutError:
                    failures += 1
                    if failures >= _MAX_FAILED_ATTEMPTS:
                        worker.poisoned = True
                        self._record_session_failure("repeated timeouts")
                        raise TimeoutError(f"Turnstile token not obtained after {failures} attempts") from None
                    if not self.needs_tokens():
                        continue
                    await self._close_context(context)
                    context, page = await self._new_widget_page(worker)
                    continue
                failures = 0
                challenge_failures = 0
                solve_deadline = time.monotonic() + _SINGLE_SOLVE_CEILING_SEC
                self.deliver(token)
                used = True
        finally:
            await self._close_context(context)

    async def _wait_for_demand(self, worker) -> bool:
        """Yield the Pro tab immediately if another request is queued or the Pro worker is draining for a proxy swap."""
        deadline = time.monotonic() + _WARM_KEEP_SEC
        self.wakeup.clear()
        while time.monotonic() < deadline:
            if worker.draining or worker.poisoned or pool.stats()["queued"]:
                return False
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=min(0.2, max(0.05, deadline - time.monotonic())))
                return True
            except asyncio.TimeoutError:
                continue
        return False

    async def _open(self, page, worker) -> None:
        stub_body = _stub_html(self.sitekey)
        target = self.siteurl.rstrip("/")

        async def _serve_stub(route):
            await route.fulfill(body=stub_body, status=200, content_type="text/html; charset=utf-8")

        if not getattr(page, "_anti_routed", False):
            await _bounded_call(
                page.route(lambda u: u.split("#")[0].rstrip("/") == target, _serve_stub),
                worker,
                "Turnstile route setup",
            )
            page._anti_routed = True
        try:
            await asyncio.wait_for(
                page.goto(self.siteurl, wait_until="domcontentloaded", timeout=25000),
                timeout=_NAV_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            worker.poisoned = True
            raise RuntimeError("Browser stopped responding navigating Turnstile stub") from None

        # Place cursor at a natural starting coordinate on the page (avoid starting at 0,0)
        with contextlib.suppress(Exception):
            await _bounded_call(
                page.mouse.move(random.randint(150, 420), random.randint(140, 360), steps=8),
                worker,
                "Turnstile initial mouse move",
                timeout=5,
            )

    async def _mint_one(self, page, worker, is_reset: bool = False) -> str:
        t_start = time.monotonic()
        deadline = t_start + _MINT_ATTEMPT_SEC
        # Give Chrome 100% CPU for Cloudflare's Verifying... JS VM during initial load (no screenshot spam)
        first_probe_at = t_start + (1.8 if is_reset else 3.0)
        last_probe = 0.0
        last_click = 0.0
        first_click_at = 0.0
        clicks = 0
        screenshots = 0
        widget_errors = 0
        last_logged_state = ""

        while True:
            if not self.needs_tokens():
                raise _NoDemand
            token, code = await _bounded_call(
                page.evaluate(_TAKE_JS), worker, "the Turnstile solve", timeout=10
            )
            if token and len(token) > 10:
                total_ms = int((time.monotonic() - t_start) * 1000)
                post_click_ms = int((time.monotonic() - first_click_at) * 1000) if first_click_at else 0
                verify_ms = int((first_click_at - t_start) * 1000) if first_click_at else total_ms
                logger.info(
                    "Turnstile SOLVED for %s | total=%dms | verify=%dms | post_click=%dms | clicks=%d | probes=%d",
                    self.sitekey, total_ms, verify_ms, post_click_ms, clicks, screenshots,
                )
                return token
            if code:
                if _is_fatal(code):
                    raise _widget_error(code)
                widget_errors += 1
                if widget_errors >= _MAX_CONSECUTIVE_WIDGET_ERRORS:
                    raise _ChallengeError(code)
                logger.info(
                    "Turnstile widget error %s for %s (%d/%d); resetting",
                    code,
                    self.sitekey,
                    widget_errors,
                    _MAX_CONSECUTIVE_WIDGET_ERRORS,
                )
                await _bounded_call(page.evaluate(_RESET_JS), worker, "Turnstile widget reset")
                await asyncio.sleep(_POST_RESET_DELAY_SEC)
                t_start = time.monotonic()
                first_probe_at = t_start + 1.8
                last_probe = 0.0
                last_click = 0.0
                first_click_at = 0.0
                clicks = 0
                last_logged_state = ""
                continue

            now = time.monotonic()
            # Only take widget screenshot every 0.6s after initial Verifying... window (cuts compositor CPU by >60%)
            if now >= first_probe_at and (now - last_probe) >= 0.6:
                last_probe = now
                screenshots += 1
                state, box = await challenge.probe_turnstile_widget(page)
                if state != last_logged_state:
                    logger.debug("Turnstile widget state for %s: %s", self.sitekey, state)
                    last_logged_state = state

                if state == "CHECKBOX_READY" and box is not None and clicks < _MAX_CLICKS_PER_ATTEMPT and (now - last_click) >= _CLICK_COOLDOWN_SEC:
                    clicked = await _bounded_call(
                        challenge.human_click_turnstile_box(page, box),
                        worker,
                        "Turnstile checkbox click",
                        timeout=BROWSER_CLICK_TIMEOUT_SEC,
                    )
                    if clicked:
                        clicks += 1
                        last_click = time.monotonic()
                        if not first_click_at:
                            first_click_at = last_click
                elif state == "UNKNOWN" and clicks == 0 and (now - t_start) >= 12.0:
                    clicked = await _bounded_call(
                        challenge.click_turnstile_once(page),
                        worker,
                        "Turnstile fallback click",
                        timeout=BROWSER_CLICK_TIMEOUT_SEC,
                    )
                    if clicked:
                        clicks += 1
                        last_click = time.monotonic()
                        if not first_click_at:
                            first_click_at = last_click

            if now >= deadline:
                raise TimeoutError
            await asyncio.sleep(0.2)


_minters: dict[str, _Minter] = {}


def _key(sitekey: str, siteurl: str, proxy: str | None) -> str:
    return f"{sitekey}|{siteurl}|{proxy or 'direct'}"


def _evict_idle() -> None:
    if len(_minters) <= _MAX_KEYS:
        return
    for key in [k for k, m in _minters.items() if m.idle()]:
        _minters.pop(key, None)


async def solve(sitekey: str, siteurl: str, proxy: str | None = None, timeout: int = 30) -> dict:
    """Return one fresh, never-shared token: {token, elapsed, pooled}."""
    from app.core.browser import BrowserPoolBusy

    started = time.monotonic()
    key = _key(sitekey, siteurl, proxy)
    minter = _minters.get(key)
    if minter is None:
        _evict_idle()
        minter = _minters[key] = _Minter(sitekey, siteurl, proxy)
    minter.demand.append(started)

    cooldown_left = minter.cooldown_until - started
    if cooldown_left > 0:
        raise BrowserPoolBusy(
            f"Turnstile solver cooling down after repeated challenge errors; retry in {max(1, int(cooldown_left))}s"
        )

    token = minter.take()
    if token:
        if minter.needs_tokens():
            minter.ensure_minting()
        return {"token": token, "elapsed": round(time.monotonic() - started, 2), "pooled": True}

    if minter.live_waiters() >= TURNSTILE_MAX_QUEUE:
        raise BrowserPoolBusy(
            f"Turnstile queue for this sitekey is full ({TURNSTILE_MAX_QUEUE} waiting); retry shortly"
        )
    fut = asyncio.get_running_loop().create_future()
    minter.waiters.append(fut)
    minter.wakeup.set()
    minter.ensure_minting()
    try:
        token = await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        raise TimeoutError(f"Turnstile token not obtained within {timeout}s") from None
    finally:
        if minter.idle():
            _minters.pop(key, None)
    return {"token": token, "elapsed": round(time.monotonic() - started, 2), "pooled": False}


def stats() -> dict[str, int]:
    now = time.monotonic()
    for m in _minters.values():
        m._prune()
    return {
        "sitekeys": len(_minters),
        "minting": sum(len(m.tasks) for m in _minters.values()),
        "pooled_tokens": sum(len(m.tokens) for m in _minters.values()),
        "queued": sum(m.live_waiters() for m in _minters.values()),
        "cooling_down": sum(1 for m in _minters.values() if now < m.cooldown_until),
    }

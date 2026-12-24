"""Turnstile/challenge page probes and spinner-aware humanized checkbox clicker.

All functions take a Playwright `page` and are safe to call repeatedly inside a solve loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import random
import time
from typing import Any

from app.core.utils.playwright import bounded as _bounded
from app.core.utils.turnstile_js import (
    FIND_CHECKBOX_JS as _FIND_CHECKBOX_JS,
    IS_BYPASSED_JS as _IS_BYPASSED_JS,
    TURNSTILE_STATE_JS as _TURNSTILE_STATE_JS,
)

logger = logging.getLogger(__name__)

# After a click: longest wait for the page's reaction, and how long navigation must stay quiet to count as finished
_POST_CLICK_MAX_SEC = 15.0
_POST_CLICK_SETTLE_SEC = 1.5


async def is_bypassed(page: Any) -> bool:
    """Check if challenge wall has cleared via fast in-browser DOM probe."""
    try:
        return bool(await _bounded(page.evaluate(_IS_BYPASSED_JS)))
    except Exception:
        return False


async def turnstile_pending(page: Any) -> bool:
    """True when an embedded Turnstile widget exists on the page and has not yet issued a token."""
    try:
        state = await _bounded(page.evaluate(_TURNSTILE_STATE_JS))
        return bool(state and state.get("present") and not state.get("solved"))
    except Exception:
        return False


async def has_selector(page: Any, selector: str) -> bool:
    """True when the CSS selector currently matches an element in the live DOM."""
    try:
        if await _bounded(page.query_selector(selector)) is not None:
            return True
        if selector.startswith("."):
            cls_name = selector[1:]
            return await _bounded(page.query_selector(f"[class*='{cls_name}']")) is not None
        return False
    except Exception:
        return False


async def is_ready(page: Any, selector: str | None) -> bool:
    """Wall cleared, no pending embedded Turnstile, and (if requested) target selector rendered."""
    if not await is_bypassed(page):
        return False
    if await turnstile_pending(page):
        return False
    return selector is None or await has_selector(page, selector)


def classify_widget_png(png_bytes: bytes) -> str:
    """Classify Turnstile widget visual state from a 300x65..70 widget crop.

    Returns one of: 'LOADING', 'SPINNING', 'CHECKBOX_READY', 'SOLVED_GREEN', 'ERROR_RED', 'UNKNOWN'.
    Never clicks while 'LOADING' or 'SPINNING' so Cloudflare does not flag premature clicks with 600010.
    """
    try:
        from PIL import Image
    except Exception:
        return "UNKNOWN"

    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    w, h = im.size
    if w < 50 or h < 30:
        return "LOADING"

    green_px = 0
    red_px = 0
    dark_px = 0
    y0, y1 = max(0, int(h * 0.22)), min(h, int(h * 0.78))
    x0, x1 = max(0, 12), min(w, 46)
    for y in range(y0, y1):
        for x in range(x0, x1):
            r, g, b = im.getpixel((x, y))
            if g > r + 15 and g > b + 15:
                green_px += 1
            elif r > g + 35 and r > b + 35:
                red_px += 1
            elif r < 140 and g < 140 and b < 140:
                dark_px += 1

    if red_px >= 15:
        return "ERROR_RED"
    if green_px >= 500:
        return "SOLVED_GREEN"
    if green_px >= 12:
        return "SPINNING"
    if dark_px >= 8:
        return "CHECKBOX_READY"
    return "LOADING"


async def _find_turnstile_box(page: Any, container_selector: str = ".turnstile") -> dict[str, float] | None:
    """Locate the Turnstile widget bounding box without scrolling or mutating the viewport."""
    with contextlib.suppress(Exception):
        loc = page.locator(container_selector).first
        if await loc.count() > 0:
            box = await _bounded(loc.bounding_box(), timeout=5)
            if box and box["width"] >= 200 and box["height"] >= 50:
                return box

    for frame in page.frames:
        if "challenges.cloudflare" not in (frame.url or ""):
            continue
        with contextlib.suppress(Exception):
            frame_el = await _bounded(frame.frame_element(), timeout=5)
            box = await _bounded(frame_el.bounding_box(), timeout=5)
            if box and box["width"] >= 200 and box["height"] >= 50:
                return box
    return None


async def probe_turnstile_widget(page: Any, container_selector: str = ".turnstile") -> tuple[str, dict[str, float] | None]:
    """Return (visual_state, bounding_box) using a non-scrolling clip screenshot of the Turnstile widget."""
    box = await _find_turnstile_box(page, container_selector=container_selector)
    if not box:
        return "LOADING", None
    try:
        png = await _bounded(page.screenshot(clip=box), timeout=5)
        return classify_widget_png(png), box
    except Exception as exc:
        logger.debug("Turnstile widget screenshot probe failed: %s", exc)
        return "UNKNOWN", box


async def human_click_turnstile_box(page: Any, box: dict[str, float]) -> bool:
    """Move cursor naturally from a nearby offset point and click the Turnstile checkbox once."""
    cx = box["x"] + min(28.0, box["width"] * 0.15) + random.uniform(-3.0, 3.0)
    cy = box["y"] + box["height"] / 2.0 + random.uniform(-3.0, 3.0)
    approach_x = max(10.0, cx - random.uniform(45.0, 95.0))
    approach_y = max(10.0, cy + random.uniform(-25.0, 25.0))

    logger.info("Turnstile checkbox READY: humanized click at (%.1f, %.1f)", cx, cy)
    await page.mouse.move(approach_x, approach_y, steps=random.randint(8, 12))
    await asyncio.sleep(random.uniform(0.12, 0.25))
    await page.mouse.move(cx, cy, steps=random.randint(10, 14))
    await asyncio.sleep(random.uniform(0.08, 0.16))
    await page.mouse.click(cx, cy)
    await asyncio.sleep(0.5)
    return True


async def click_turnstile_once(page: Any) -> bool:
    """Spinner-aware Turnstile clicker: waits through LOADING/SPINNING and clicks once when CHECKBOX_READY.

    Also retains shadow-DOM/selector fallback for embedded Turnstile / interstitial pages on /fetch.
    """
    state, box = await probe_turnstile_widget(page)
    if state in ("LOADING", "SPINNING"):
        logger.debug("Turnstile widget state=%s; waiting (skipping premature click)", state)
        return False
    if state == "SOLVED_GREEN":
        return False
    if state == "CHECKBOX_READY" and box is not None:
        return await human_click_turnstile_box(page, box)

    # Fallback for interstitials / non-standard widgets where clip classification returned UNKNOWN
    cf_frames = [f for f in page.frames if "challenges.cloudflare" in (f.url or "")]
    for frame in cf_frames:
        for sel in ('[role="checkbox"]', '.ctp-checkbox-label', 'input[type="checkbox"]', '.cb-i'):
            with contextlib.suppress(Exception):
                el = frame.locator(sel).first
                if await el.is_visible(timeout=300):
                    await el.click(timeout=1000, force=True)
                    logger.info("Turnstile frame clicked selector: '%s'", sel)
                    await asyncio.sleep(0.5)
                    return True

        try:
            info = await _bounded(frame.evaluate(_FIND_CHECKBOX_JS))
            if info and info.get("found") and info.get("w", 0) > 0 and not info.get("checked") and 0 < info.get("x", 0) <= 60:
                frame_el = await _bounded(frame.frame_element())
                fbox = await _bounded(frame_el.bounding_box())
                if fbox:
                    return await human_click_turnstile_box(
                        page,
                        {"x": fbox["x"], "y": fbox["y"], "width": fbox["width"], "height": fbox["height"]},
                    )
        except Exception as e:
            logger.debug("Turnstile frame evaluate exception: %s", e)

    return False


async def await_click_outcome(page: Any, chain: list, downloads: list) -> str:
    """After a click, wait for what the page does next: a download, one or more navigations, or nothing."""
    start_url = page.url
    seen = len(chain)
    last_change: float | None = None
    deadline = time.monotonic() + _POST_CLICK_MAX_SEC
    while time.monotonic() < deadline:
        await asyncio.sleep(0.4)
        if downloads:
            return "file download started"
        now = time.monotonic()
        if len(chain) != seen:
            seen, last_change = len(chain), now
        elif last_change is None and page.url != start_url:
            last_change = now
        if last_change is not None and now - last_change >= _POST_CLICK_SETTLE_SEC:
            return f"navigated to {page.url}"
    return "no navigation within the wait window"

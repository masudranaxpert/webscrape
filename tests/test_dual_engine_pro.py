"""Tests for CloakBrowser Pro (v159) single-seat swap, v146 overflow, idle shutdown, and spinner classifier."""

import asyncio
import io
import sys
import time
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.core.browser as browser_mod
from app.core.browser import BrowserPool, _Worker
from app.core.utils.challenge import classify_widget_png


class _TrackedBrowser:
    def __init__(self, events: list[str], name: str):
        self.closed = False
        self._events = events
        self._name = name

    def is_connected(self):
        return not self.closed

    async def close(self):
        await asyncio.sleep(0.02)
        self.closed = True
        self._events.append(f"close:{self._name}")


def test_pro_swap_drains_and_closes_old_before_launching_new():
    """When Turnstile requests Pro on a custom proxy, old Pro must finish tabs & close BEFORE new Pro launches."""
    async def run():
        events: list[str] = []
        pool = BrowserPool(max_tabs=5, headless=True, max_lifetime_sec=300, max_browsers=1, geoip=False)

        async def fake_launch(key, proxy):
            tag = proxy or "direct"
            events.append(f"launch:{tag}")
            return _Worker(
                key=key,
                proxy=proxy,
                browser=_TrackedBrowser(events, tag),
                created_at=time.monotonic(),
                last_used=time.monotonic(),
                licensed=True,
            )

        pool._launch_worker = fake_launch
        far = time.monotonic() + 5.0

        # 1. Start default Pro worker with 1 active tab
        w_default = await pool._acquire(None, far, require_pro=True)
        assert w_default.proxy is None and w_default.licensed

        # 2. Custom-proxy Turnstile requests Pro -> must drain w_default and wait
        swap_task = asyncio.create_task(pool._acquire("http://custom:8899", far, require_pro=True))
        await asyncio.sleep(0.05)
        assert w_default.draining, "Pro worker was not marked draining for proxy swap"
        assert not swap_task.done(), "New Pro launched while old Pro still had an active tab!"

        # 3. Release old tab -> old Pro closes cleanly BEFORE new Pro launches
        await pool._release(w_default)
        w_custom = await asyncio.wait_for(swap_task, timeout=2.0)
        assert w_custom.proxy == "http://custom:8899"
        assert w_default.browser.closed
        assert events == ["launch:direct", "close:direct", "launch:http://custom:8899"], f"Bad lifecycle order: {events}"
        await pool._release(w_custom)

    asyncio.run(run())


def test_idle_shutdown_closes_default_pro_browser():
    async def run():
        events: list[str] = []
        pool = BrowserPool(max_tabs=5, headless=True, max_lifetime_sec=300, max_browsers=1, geoip=False, idle_shutdown_sec=0.05)

        async def fake_launch(key, proxy):
            events.append("launch")
            return _Worker(
                key=key,
                proxy=proxy,
                browser=_TrackedBrowser(events, "pro"),
                created_at=time.monotonic(),
                last_used=time.monotonic() - 1.0,
                licensed=True,
            )

        pool._launch_worker = fake_launch
        w = await pool._acquire(None, time.monotonic() + 2, require_pro=True)
        await pool._release(w)
        w.last_used = time.monotonic() - 1.0
        await pool.maintain_once()
        assert w.browser.closed and len(pool._workers) == 0
        assert events == ["launch", "close:pro"]

    asyncio.run(run())


def _make_widget_png(bg=(250, 250, 250), icon_color=None, icon_box=(16, 22, 40, 46)) -> bytes:
    im = Image.new("RGB", (300, 69), bg)
    if icon_color is not None:
        for y in range(icon_box[1], icon_box[3]):
            for x in range(icon_box[0], icon_box[2]):
                im.putpixel((x, y), icon_color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_spinner_aware_widget_classifier():
    # Blank loading widget
    assert classify_widget_png(_make_widget_png()) == "LOADING"
    # Green spinner dots (smaller area: ~60 green pixels)
    assert classify_widget_png(_make_widget_png(icon_color=(30, 170, 50), icon_box=(20, 25, 28, 33))) == "SPINNING"
    # Solid green checkmark circle (>= 500 green pixels)
    assert classify_widget_png(_make_widget_png(icon_color=(20, 160, 60), icon_box=(14, 18, 44, 48))) == "SOLVED_GREEN"
    # Neutral dark checkbox border (no green/red)
    assert classify_widget_png(_make_widget_png(icon_color=(90, 90, 90), icon_box=(20, 25, 32, 37))) == "CHECKBOX_READY"
    # Red error icon
    assert classify_widget_png(_make_widget_png(icon_color=(210, 30, 30), icon_box=(20, 25, 32, 37))) == "ERROR_RED"

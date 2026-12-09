"""Which app's window is in front at a point on screen (macOS).

The prompt area is read only while a game app (a browser, config "gameApps") is in front there: with
Messages, Slack or a terminal over the game, their text ("Name", a member list)
would otherwise be read as a prompt.
"""

import time

def frontAppAt(x, y, windows=None):
    """Owner name of the frontmost normal window containing screen point (x, y), or None when
    unknown (not macOS, or no window there). windows: CGWindowListCopyWindowInfo-style dicts,
    front to back; read from the system when omitted."""
    if windows is None:
        try:
            import Quartz
        except ImportError:
            return None
        windows = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ) or []
    for window in windows:
        if window.get("kCGWindowLayer", 0) != 0:
            continue  # menu bar, Dock, notifications
        bounds = window.get("kCGWindowBounds") or {}
        left, top = bounds.get("X", 0), bounds.get("Y", 0)
        if left <= x < left + bounds.get("Width", 0) and top <= y < top + bounds.get("Height", 0):
            return window.get("kCGWindowOwnerName")
    return None


class FrontWindowCheck:
    """Is one of `apps` in front over `region`? Cached for `maxAgeS` (the lookup takes ~20ms)."""

    def __init__(self, apps, maxAgeS=1.0):
        self.apps = set(apps or ())
        self.maxAgeS = maxAgeS
        self._cached = None  # (region center, checked at, result)

    def ok(self, region):
        if not self.apps or not region:
            return True
        center = (region["left"] + region["width"] / 2, region["top"] + region["height"] / 2)
        now = time.monotonic()
        if self._cached and self._cached[0] == center and now - self._cached[1] < self.maxAgeS:
            return self._cached[2]
        app = frontAppAt(*center)
        result = app is None or app in self.apps
        self._cached = (center, now, result)
        return result

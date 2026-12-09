"""Grab a screen region and decide whether the pixels changed.

macOS: the system `screencapture` tool (~0.1s a grab). mss's CGWindowListCreateImage call stalls
for 30s on every grab on macOS 26, which left the helper a whole round behind.
Elsewhere: mss.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass

import mss
import numpy as np

SCREENCAPTURE = "/usr/sbin/screencapture"

PIXEL_DELTA = 30  # per-channel difference that counts as a changed pixel


@dataclass
class Frame:
    raw: bytes  # BGRA
    width: int
    height: int
    capturedAt: float  # time.time() when grabbed


class RegionWatcher:
    """Not thread-safe: create and use it on one thread (mss requirement)."""

    def __init__(self, region, changeThreshold=0.002, retina=True):
        self.region = region
        self.changeThreshold = changeThreshold
        self.previous = None
        self.sct = None
        self.screencapture = ScreencaptureGrabber(retina) if useScreencapture() else None
        if not self.screencapture:
            if sys.platform == "darwin":
                setRetinaCapture(retina)
            self.sct = mss.MSS()

    def grab(self):
        if self.screencapture:
            return self.screencapture.grab(self.region)
        shot = self.sct.grab(self.region)
        return Frame(bytes(shot.raw), shot.width, shot.height, time.time())

    def changed(self, frame):
        """True on the first frame and whenever enough sampled pixels differ."""
        rowBytes = len(frame.raw) // frame.height
        pixels = np.frombuffer(frame.raw, np.uint8).reshape(frame.height, rowBytes // 4, 4)
        sample = pixels[::2, : frame.width : 2, :3].astype(np.int16)
        previous, self.previous = self.previous, sample
        if previous is None or previous.shape != sample.shape:
            return True
        diff = np.abs(sample - previous).max(axis=2)
        return (diff > PIXEL_DELTA).mean() > self.changeThreshold

    def close(self):
        if self.sct:
            self.sct.close()
        if self.screencapture:
            self.screencapture.close()


def useScreencapture():
    return sys.platform == "darwin" and os.path.exists(SCREENCAPTURE)


class ScreencaptureGrabber:
    """One region grab = one run of macOS's screencapture tool into a private temp file, decoded
    with Quartz into BGRA. retina=False scales to 1 pixel per screen point (faster OCR)."""

    def __init__(self, retina=True):
        import Quartz

        self.Quartz = Quartz
        self.retina = retina
        self.dir = tempfile.mkdtemp(prefix="krillionhelper-")
        self.path = os.path.join(self.dir, "frame.png")
        self.colorSpace = Quartz.CGColorSpaceCreateDeviceRGB()

    def capturePng(self, region=None):
        """PNG bytes of the region (or the whole main display), at full pixel resolution."""
        self._run(region)
        with open(self.path, "rb") as f:
            return f.read()

    def grab(self, region):
        Q = self.Quartz
        capturedAt = time.time()
        self._run(region)
        url = Q.CFURLCreateFromFileSystemRepresentation(None, self.path.encode(), len(self.path.encode()), False)
        source = Q.CGImageSourceCreateWithURL(url, None)
        image = Q.CGImageSourceCreateImageAtIndex(source, 0, None) if source else None
        if image is None:
            raise RuntimeError("screencapture produced no image (Screen Recording permission?)")
        if self.retina:
            width, height = Q.CGImageGetWidth(image), Q.CGImageGetHeight(image)
        else:
            width, height = int(region["width"]), int(region["height"])
        context = Q.CGBitmapContextCreate(
            None, width, height, 8, width * 4, self.colorSpace,
            Q.kCGBitmapByteOrder32Little | Q.kCGImageAlphaNoneSkipFirst,
        )
        Q.CGContextSetInterpolationQuality(context, Q.kCGInterpolationMedium)
        Q.CGContextDrawImage(context, Q.CGRectMake(0, 0, width, height), image)
        drawn = Q.CGBitmapContextCreateImage(context)
        rowBytes = Q.CGImageGetBytesPerRow(drawn)
        raw = bytes(Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(drawn)))
        if rowBytes != width * 4:  # drop row padding so Frame rows are exactly width pixels
            raw = b"".join(raw[y * rowBytes : y * rowBytes + width * 4] for y in range(height))
        return Frame(raw, width, height, capturedAt)

    def _run(self, region):
        command = [SCREENCAPTURE, "-x", "-t", "png"]
        if region:
            command += ["-R", ",".join(str(int(region[k])) for k in ("left", "top", "width", "height"))]
        else:
            command += ["-m"]
        result = subprocess.run(command + [self.path], capture_output=True, timeout=10)
        if result.returncode != 0:
            raise RuntimeError(f"screencapture failed: {result.stderr.decode(errors='replace').strip()}")

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def setRetinaCapture(enabled):
    """mss asks macOS for 1x ("nominal") pixels; dropping that flag gives full Retina pixels."""
    import mss.darwin as darwin

    options = darwin.kCGWindowImageBoundsIgnoreFraming | darwin.kCGWindowImageShouldBeOpaque
    if not enabled:
        options |= darwin.kCGWindowImageNominalResolution
    darwin.IMAGE_OPTIONS = options

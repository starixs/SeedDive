"""Pure-Pillow image helpers: downscale, JPEG encode and change gating."""

from __future__ import annotations

import io

from PIL import Image, ImageChops, ImageStat

THUMB = (96, 60)


def fit_size(width: int, height: int, max_edge: int) -> tuple[int, int]:
    """Size with the long edge capped at max_edge, aspect kept, never upscaled."""
    long_edge = max(width, height)
    if long_edge <= max_edge:
        return width, height
    s = max_edge / long_edge
    return max(1, round(width * s)), max(1, round(height * s))


def downscale(img: Image.Image, max_edge: int) -> Image.Image:
    size = fit_size(img.width, img.height, max_edge)
    if size == img.size:
        return img
    return img.resize(size, Image.Resampling.BILINEAR)


def draft(img: Image.Image, size: tuple[int, int]) -> tuple[float, float, float, float] | None:
    """Decode a JPEG at the smallest power-of-two reduction that still covers
    `size`, before the caller resizes it down to `size`.

    libjpeg can skip DCT coefficients (1/2, 1/4, 1/8), so decoding a large
    capture for a small copy costs a fraction of the pixels. The reduced image
    is never smaller than `size`, leaving the resize at least as many pixels
    as it returns. Pillow reports the valid source box of the reduced decode
    (it can extend past an integer pixel for odd sizes); pass it to
    `resize(..., box=...)` so edge coordinates keep their full-image position.
    Returns None when no reduced decode was configured. Other formats ignore
    the request; an image already within the requested size is left as it is."""
    result = img.draft(img.mode, size)
    if isinstance(result, tuple) and len(result) == 2 and result[1] is not None:
        return result[1]
    return None


def encode_jpeg(img: Image.Image, quality: int = 70) -> bytes:
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def thumbnail(img: Image.Image) -> Image.Image:
    return img.convert("L").resize(THUMB, Image.Resampling.BILINEAR)


def diff_score(a: Image.Image | None, b: Image.Image) -> float:
    """Mean absolute difference of two gray thumbnails, 0..255. None -> 255."""
    if a is None:
        return 255.0
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


class ChangeGate:
    """Keep a frame when it differs enough from the last kept frame, or when
    `heartbeat_s` has passed so the model never works from a stale view."""

    def __init__(self, threshold: float = 1.5, heartbeat_s: float = 2.0):
        self.threshold = threshold
        self.heartbeat_s = heartbeat_s
        self.last_thumb: Image.Image | None = None
        self.last_kept_t: float | None = None

    def check(self, img: Image.Image, t: float) -> tuple[bool, bool, float]:
        """Return (keep, changed, score)."""
        th = thumbnail(img)
        score = diff_score(self.last_thumb, th)
        changed = score >= self.threshold
        heartbeat = self.last_kept_t is None or (t - self.last_kept_t) >= self.heartbeat_s
        keep = changed or heartbeat
        if keep:
            self.last_thumb = th
            self.last_kept_t = t
        return keep, changed, score

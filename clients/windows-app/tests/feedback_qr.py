"""Unit tests for Windows WeChat feedback group QR validation, caching, and edition gating."""

import base64
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(ROOT))

import bridge  # noqa: E402

SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SAMPLE_PNG_2 = b"\x89PNG\r\n\x1a\n" + b"\x01" * 40
SAMPLE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
SAMPLE_WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 16


def test_url_validation():
    assert bridge.validate_feedback_qr_url("https://api.raixis.com/api/feedback/stardive-wechat-qr.png")
    assert bridge.validate_feedback_qr_url("https://www.starixs.com/assets/qr.png")
    assert bridge.validate_feedback_qr_url("https://raixis.com:443/qr.png")
    for bad in [
        None,
        "",
        "http://api.raixis.com/api/feedback/stardive-wechat-qr.png",
        "https://api.raixis.com:8443/api/feedback/stardive-wechat-qr.png",
        "https://user:pass@" + "api.raixis.com/qr.png",
        "https://api.raixis.com.evil.example/qr.png",
        "https://api.raixis%2ecom/qr.png",
        "https://example.com/qr.png",
    ]:
        assert bridge.validate_feedback_qr_url(bad) is None, f"expected reject for {bad!r}"


def test_image_header_validation():
    assert bridge.detect_feedback_qr_mime(SAMPLE_PNG) == "image/png"
    assert bridge.detect_feedback_qr_mime(SAMPLE_JPEG) == "image/jpeg"
    assert bridge.detect_feedback_qr_mime(SAMPLE_WEBP) == "image/webp"
    assert bridge.detect_feedback_qr_mime(b"<html>502 Bad Gateway</html>") is None
    assert bridge.detect_feedback_qr_mime(b"\x89PNG") is None
    assert bridge.detect_feedback_qr_mime(b"\x89PNG\r\n\x1a\n" + b"x" * (bridge.FEEDBACK_QR_MAX_BYTES + 1)) is None


def test_fetch_and_cache_lifecycle():
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "wechat-feedback-qr.png"

        # Open-source build must never call remote fetcher.
        called = []
        with mock.patch.object(bridge, "is_official_build", return_value=False):
            res = bridge.fetch_feedback_qr(
                {"remote": True}, cache_path=cache, fetcher=lambda u: called.append(u) or (SAMPLE_PNG, "image/png")
            )
            assert res == {"ok": True, "source": "disabled", "dataUrl": ""}
            assert called == []

        # Official build: remote success writes cache and returns base64 data URI.
        with mock.patch.object(bridge, "is_official_build", return_value=True):
            res = bridge.fetch_feedback_qr(
                {"remote": True}, cache_path=cache, fetcher=lambda _u: (SAMPLE_PNG, "image/png")
            )
            assert res["ok"] is True
            assert res["source"] == "remote"
            assert res["dataUrl"] == "data:image/png;base64," + base64.b64encode(SAMPLE_PNG).decode("ascii")
            assert cache.read_bytes() == SAMPLE_PNG

            # Remote failure falls back to existing cache without overwriting it.
            res2 = bridge.fetch_feedback_qr({"remote": True}, cache_path=cache, fetcher=lambda _u: (None, None))
            assert res2["ok"] is True
            assert res2["source"] == "cache"
            assert res2["dataUrl"] == res["dataUrl"]
            assert cache.read_bytes() == SAMPLE_PNG

            # Remote update replaces cache atomically.
            res3 = bridge.fetch_feedback_qr(
                {"remote": True}, cache_path=cache, fetcher=lambda _u: (SAMPLE_PNG_2, "image/png")
            )
            assert res3["source"] == "remote"
            assert cache.read_bytes() == SAMPLE_PNG_2

            # Missing cache + offline falls back cleanly to bundled asset.
            cache.unlink()
            res4 = bridge.fetch_feedback_qr({"remote": True}, cache_path=cache, fetcher=lambda _u: (None, None))
            assert res4 == {"ok": True, "source": "bundled", "dataUrl": ""}


if __name__ == "__main__":
    test_url_validation()
    test_image_header_validation()
    test_fetch_and_cache_lifecycle()
    print("PASS feedback_qr URL allowlist, image header validation, cache fallback, and edition gating")

import struct

from freefall.live.local_wake import WakeBuffer


def block(n):
    return struct.pack("<h", n) * 480


def test_cold_fan_then_soft_syllables():
    w = WakeBuffer()
    for i in range(250):
        assert w.feed(block(160 + i % 5)) is None
    for level in (60, 180, 310):
        assert w.feed(block(level)) is None
    prefix = w.feed(block(235))
    assert prefix.endswith(b"".join(map(block, (60, 180, 310, 235))))


def test_sparse_impulse_train_never_opens_or_extends_a_call():
    pulse = struct.pack("<h", 28000) + bytes(958)
    w = WakeBuffer()
    for _ in range(30):
        assert not w.feed(pulse)
        assert not w.speech(pulse)
    for n in (250, 320):
        assert w.feed(block(n)) is None
    assert w.feed(block(500)) is not None

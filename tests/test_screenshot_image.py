import struct

import pytest
from PySide6.QtGui import QImage

from applicant_scout.screenshot_image import read_screenshot
from applicant_scout.qr_geometry import zbar_pixels


def _header(kind, depth, flags=32, width=3, height=2):
    return struct.pack("<BBB9xHHBB", 2, 0, kind, width, height, depth, flags) + b"ID"


@pytest.mark.parametrize("depth", [8, 24, 32])
@pytest.mark.parametrize("flags", [0, 16, 32, 48])
@pytest.mark.parametrize("rle", [False, True])
def test_footerless_tga_row_order_and_odd_width(tmp_path, depth, flags, rle):
    path = tmp_path / "Снимок.TGA"
    kind = (3 if depth == 8 else 2) + (8 if rle else 0)
    def pixel(v):
        return bytes([v]) * min(depth // 8, 3) + (b"\x00" if depth == 32 else b"")
    # Two equal values followed by a raw packet crossing the scanline.
    payload = (b"\x81" + pixel(12) + b"\x03" if rle else pixel(12) * 2)
    payload += b"".join(pixel(v) for v in (25, 50, 100, 200))
    path.write_bytes(_header(kind, depth, flags) + payload)
    image = read_screenshot(path)
    path.rename(tmp_path / "closed.tga")
    rows = [bytes([12, 12, 25]), bytes([50, 100, 200])]
    if not flags & 32:
        rows.reverse()
    if flags & 16:
        rows = [row[::-1] for row in rows]
    assert zbar_pixels(image) == (b"".join(rows), 3, 2)


@pytest.mark.parametrize("payload", [
    b"bad", _header(2, 24) + bytes(17), _header(10, 24) + b"\x86" + bytes(3),
    _header(2, 24, width=65535, height=65535), _header(2, 24, width=0),
])
def test_invalid_tga_does_not_yield_partial_frame(tmp_path, payload):
    path = tmp_path / "test.tga"
    path.write_bytes(payload)
    with pytest.raises(ValueError):
        read_screenshot(path)
    assert path.read_bytes() == payload


def test_incomplete_jpeg_can_be_retried(tmp_path):
    path = tmp_path / "Снимок.jpg"
    image = QImage(17, 7, QImage.Format.Format_RGB32)
    image.fill(0xFFFFFFFF)
    assert image.save(str(path))
    complete = path.read_bytes()
    path.write_bytes(complete[:-2])
    with pytest.raises(ValueError, match="Incomplete JPEG"):
        read_screenshot(path)
    path.write_bytes(complete)
    assert zbar_pixels(read_screenshot(path)) == (b"\xff" * 119, 17, 7)

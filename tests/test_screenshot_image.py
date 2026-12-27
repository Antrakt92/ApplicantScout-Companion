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


@pytest.mark.parametrize("kind", [2, 10])
@pytest.mark.parametrize("metadata", ["footer", "extension", "developer"])
@pytest.mark.parametrize("missing", [False, True])
def test_tga_metadata_cannot_complete_a_short_pixel_packet(tmp_path, kind, metadata, missing):
    path = tmp_path / "WoWScrnShot_123.tga"
    pixels = bytes(range(15 if missing else 18))
    data = _header(kind, 24) + (b"\x05" if kind == 10 else b"") + pixels
    extension = len(data) if metadata == "extension" else 0
    developer = len(data) if metadata == "developer" else 0
    extra = bytes(495) if extension else bytes(4) if developer else b""
    footer = struct.pack("<II", extension, developer) + b"TRUEVISION-XFILE.\x00"
    path.write_bytes(data + extra + footer)
    if missing:
        with pytest.raises(ValueError, match="Incomplete TGA"):
            read_screenshot(path)
    else:
        assert read_screenshot(path).pixelColor(2, 1).getRgb() == (17, 16, 15, 255)


@pytest.mark.parametrize("depth", [8, 24, 32])
def test_tga_mixed_packets_cross_multiple_read_blocks(tmp_path, depth):
    path = tmp_path / "WoWScrnShot_123.tga"
    step = depth // 8
    raw = b"".join(bytes([value]) * step for value in range(128))
    repeated = b"\xc8" * step
    packet = b"\x7f" + raw + b"\x82" + repeated
    header = _header(11 if depth == 8 else 10, depth, width=131, height=1040)
    path.write_bytes(header + packet * 1040)
    assert zbar_pixels(read_screenshot(path)) == (
        (bytes(range(128)) + b"\xc8" * 3) * 1040, 131, 1040
    )
    path.write_bytes(header + (packet * 1040)[:-1])
    with pytest.raises(ValueError, match="Incomplete TGA"):
        read_screenshot(path)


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

"""Read WoW screenshots into owned Qt images before starting a QR scan."""

from __future__ import annotations

import struct
from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, Qt
from PySide6.QtGui import QImage, QImageReader


# Match the default Qt decoder budget for a 32-bit image, including 8K.
_MAX_PIXELS = 64 * 1024 * 1024


def _check_size(width: int, height: int) -> None:
    if min(width, height) <= 0 or width * height > _MAX_PIXELS:
        raise ValueError(f"Invalid screenshot dimensions: {width} x {height}")


def _read_exact(stream: QFile, count: int) -> bytes:
    data = bytes(stream.read(count).data())
    if len(data) != count:
        raise ValueError("Incomplete TGA screenshot")
    return data


def _tga_pixels(stream: QFile, count: int, step: int, rle: bool) -> bytes | bytearray:
    if not rle:
        return _read_exact(stream, count * step)
    pixels = bytearray()
    while count:
        packet = _read_exact(stream, 1)[0]
        length = (packet & 127) + 1
        if length > count:
            raise ValueError("Invalid TGA run length")
        if packet & 128:
            pixels.extend(_read_exact(stream, step) * length)
        else:
            pixels.extend(_read_exact(stream, step * length))
        count -= length
    return pixels


def _read_tga(stream: QFile) -> QImage:
    # Qt's TGA plugin requires a v2 footer and does not support RLE.
    header = _read_exact(stream, 18)
    id_size, palette, kind, width, height, depth, flags = struct.unpack(
        "<BBB9xHHBB", header
    )
    _check_size(width, height)
    if palette or flags & 0xC0:
        raise ValueError("Unsupported TGA palette or interleaving")
    if kind in (3, 11) and depth == 8:
        image_format = QImage.Format.Format_Grayscale8
    elif kind in (2, 10) and depth in (24, 32):
        # Windows RGB32 stores BGRX in memory. Ignore the unused alpha byte.
        image_format = QImage.Format.Format_BGR888 if depth == 24 else QImage.Format.Format_RGB32
    else:
        raise ValueError("Unsupported TGA pixel format")
    if not stream.seek(stream.pos() + id_size):
        raise ValueError("Incomplete TGA header")
    step = depth // 8
    pixels = _tga_pixels(stream, width * height, step, kind in (10, 11))
    image = QImage(pixels, width, height, width * step, image_format)
    if image.isNull():
        raise ValueError("Invalid TGA screenshot")
    # Detach from the temporary byte buffer even when no flipping is needed.
    if flags & 0x30 == 0x20:
        return image.copy()
    axes = Qt.Orientation(0)
    if flags & 0x10:
        axes |= Qt.Orientation.Horizontal
    if not flags & 0x20:
        axes |= Qt.Orientation.Vertical
    return image.flipped(axes)


def read_screenshot(path: Path) -> QImage:
    stream = QFile(str(path))
    if not stream.open(QIODevice.OpenModeFlag.ReadOnly):
        raise OSError(stream.errorString())
    try:
        signature = bytes(stream.peek(8).data())
        if signature.startswith(b"\xff\xd8"):
            # Qt can return a partial image while WoW is still writing a JPEG.
            if not stream.seek(stream.size() - 2) or bytes(stream.read(2).data()) != b"\xff\xd9":
                raise ValueError("Incomplete JPEG screenshot")
            if not stream.seek(0):
                raise OSError(stream.errorString())
        elif signature != b"\x89PNG\r\n\x1a\n":
            if path.suffix.lower() != ".tga":
                raise ValueError("Unrecognised screenshot format")
            return _read_tga(stream)

        reader = QImageReader(stream)
        reader.setDecideFormatFromContent(True)
        size = reader.size()
        _check_size(size.width(), size.height())
        image = reader.read()
        if image.isNull():
            raise ValueError(reader.errorString())
        return image
    finally:
        stream.close()

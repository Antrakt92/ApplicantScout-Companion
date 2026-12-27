"""Synthetic QR test images without game data or decoder dependencies."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter


def screenshot_canvas(width: int, height: int, qr: QImage | None = None) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGB888)
    image.fill(QColor(20, 50, 90))
    if qr is not None:
        with QPainter(image) as painter:
            painter.drawImage(0, 0, qr)
    return image


def synthetic_recovery_qr(version: int, module_px: int = 6, quiet: int = 4) -> QImage:
    modules = 17 + 4 * version
    total = (modules + 2 * quiet) * module_px
    image = QImage(total, total, QImage.Format.Format_Grayscale8)
    image.fill(Qt.GlobalColor.white)

    with QPainter(image) as painter:
        def dark_module(x: int, y: int) -> None:
            painter.fillRect(
                (x + quiet) * module_px, (y + quiet) * module_px,
                module_px, module_px, Qt.GlobalColor.black,
            )

        for cx, cy in ((0, 0), (modules - 7, 0), (0, modules - 7)):
            for y in range(7):
                for x in range(7):
                    if x in (0, 6) or y in (0, 6) or (2 <= x <= 4 and 2 <= y <= 4):
                        dark_module(cx + x, cy + y)
        for index in range(8, modules - 8, 2):
            dark_module(index, 6)
            dark_module(6, index)
    return image

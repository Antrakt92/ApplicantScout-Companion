"""Measure and resample a fractionally scaled QR without invoking the decoder."""

from __future__ import annotations

import math

from PySide6.QtGui import QImage, QPainter


_QR_RECOVERY_WHITE_THRESHOLD = 220
_QR_RECOVERY_MIN_SIDE_PX = 84
_QR_MIN_VERSION = 1
_QR_MAX_VERSION = 40
_QR_MODULES_BASE = 17
_QR_MODULES_PER_VERSION = 4
_QR_FINDER_MODULES = 7
_QR_TIMING_PATTERN_MARGIN = 8
_QR_STANDARD_QUIET_MODULES = 4
_QR_RECOVERY_RENDER_MODULE_PX = 4
_QR_RECOVERY_QUIET_ZONES = (2, 3, _QR_STANDARD_QUIET_MODULES)
_QR_RECOVERY_MAX_FINDER_ERRORS = 6
_QR_RECOVERY_MAX_TIMING_ERRORS = 4
_QR_RECOVERY_EDGE_NONWHITE_RUN = 2
_QR_RECOVERY_BLACK_THRESHOLD = 128
_QR_RECOVERY_MIN_MODULE_PX = 2.0
_QR_RECOVERY_MAX_MODULE_PX = 10.0


def _white_edge_extent(img: QImage, *, horizontal: bool) -> int | None:
    """Measure a white square flush with the image's top-left corner."""
    major = img.width() if horizontal else img.height()
    cross = min(2, img.height() if horizontal else img.width())
    if major < _QR_RECOVERY_MIN_SIDE_PX or cross <= 0:
        return None

    def edge_is_white(index: int) -> bool:
        for offset in range(cross):
            point = (index, offset) if horizontal else (offset, index)
            if (img.pixel(*point) & 255) < _QR_RECOVERY_WHITE_THRESHOLD:
                return False
        return True

    if not edge_is_white(0):
        return None
    nonwhite_run = 0
    for index in range(1, major):
        if edge_is_white(index):
            nonwhite_run = 0
            continue
        nonwhite_run += 1
        if nonwhite_run >= _QR_RECOVERY_EDGE_NONWHITE_RUN:
            return index - 1
    return major


def _finder_pattern_errors(
    pixels: QImage,
    *,
    row: int,
    column: int,
) -> int:
    errors = 0
    last = _QR_FINDER_MODULES - 1
    for y in range(_QR_FINDER_MODULES):
        for x in range(_QR_FINDER_MODULES):
            expected_dark = (
                y in (0, last) or x in (0, last) or (2 <= y <= 4 and 2 <= x <= 4)
            )
            actual_dark = (
                (pixels.pixel(column + x, row + y) & 255) < _QR_RECOVERY_BLACK_THRESHOLD
            )
            errors += actual_dark != expected_dark
    return errors


def _timing_pattern_errors(pixels: QImage, modules: int) -> int:
    errors = 0
    timing_index = _QR_FINDER_MODULES - 1
    for index in range(
        _QR_TIMING_PATTERN_MARGIN,
        modules - _QR_TIMING_PATTERN_MARGIN,
    ):
        expected_dark = index % 2 == 0
        errors += (
            (pixels.pixel(index, timing_index) & 255) < _QR_RECOVERY_BLACK_THRESHOLD
        ) != expected_dark
        errors += (
            (pixels.pixel(timing_index, index) & 255) < _QR_RECOVERY_BLACK_THRESHOLD
        ) != expected_dark
    return errors


def _sample_qr_recovery_candidate(
    square: QImage,
    *,
    side: int,
    version: int,
    quiet: int,
) -> tuple[tuple[int, int, int], QImage] | None:
    modules = _QR_MODULES_BASE + _QR_MODULES_PER_VERSION * version
    total = modules + 2 * quiet
    module_px = side / total
    if not _QR_RECOVERY_MIN_MODULE_PX <= module_px <= _QR_RECOVERY_MAX_MODULE_PX:
        return None

    sampled = square.scaled(total, total).copy(quiet, quiet, modules, modules)
    finder_errors = _finder_pattern_errors(sampled, row=0, column=0)
    if finder_errors > _QR_RECOVERY_MAX_FINDER_ERRORS:
        return None
    finder_errors += _finder_pattern_errors(
        sampled,
        row=0,
        column=modules - _QR_FINDER_MODULES,
    )
    if finder_errors > _QR_RECOVERY_MAX_FINDER_ERRORS:
        return None
    finder_errors += _finder_pattern_errors(
        sampled,
        row=modules - _QR_FINDER_MODULES,
        column=0,
    )
    if finder_errors > _QR_RECOVERY_MAX_FINDER_ERRORS:
        return None
    timing_errors = _timing_pattern_errors(sampled, modules)
    if timing_errors > _QR_RECOVERY_MAX_TIMING_ERRORS:
        return None
    return (finder_errors + timing_errors, version, quiet), sampled


def zbar_pixels(img: QImage) -> tuple[bytes, int, int]:
    """Pack grayscale scanlines without Qt's four-byte row alignment."""
    gray = img.convertToFormat(QImage.Format.Format_Grayscale8)
    if gray.isNull():
        raise ValueError("Cannot decode an empty image")
    width, height = gray.width(), gray.height()
    data = gray.constBits()
    stride = gray.bytesPerLine()
    if stride == width:
        return bytes(data), width, height
    rows = (data[y * stride:y * stride + width] for y in range(height))
    return b"".join(rows), width, height


def _render_normalized_qr(sampled: QImage) -> QImage:
    side = sampled.width() * _QR_RECOVERY_RENDER_MODULE_PX
    margin = _QR_STANDARD_QUIET_MODULES * _QR_RECOVERY_RENDER_MODULE_PX
    total = side + 2 * margin
    normalized = QImage(total, total, QImage.Format.Format_Grayscale8)
    normalized.fill(255)
    with QPainter(normalized) as painter:
        painter.drawImage(margin, margin, sampled.scaled(side, side))
    return normalized


def _qr_recovery_candidate_versions(side: int) -> range:
    """Narrow QR versions by measured side before sampling (M3).

    A hypothesis with ``modules = 17 + 4*version`` and ``quiet`` border
    modules only survives _sample_qr_recovery_candidate when
    ``side / (modules + 2*quiet)`` falls inside the accepted module-pixel
    window. Solve that window for the version range per quiet zone and take
    the union: versions outside it score nothing, so skipping them is
    behavior-preserving while cutting the worst case from 120 hypotheses.
    """
    low = 10**9
    high = -(10**9)
    for quiet in _QR_RECOVERY_QUIET_ZONES:
        raw_low = (
            side / _QR_RECOVERY_MAX_MODULE_PX - 2 * quiet - _QR_MODULES_BASE
        ) / _QR_MODULES_PER_VERSION
        raw_high = (
            side / _QR_RECOVERY_MIN_MODULE_PX - 2 * quiet - _QR_MODULES_BASE
        ) / _QR_MODULES_PER_VERSION
        # WHY: the epsilon keeps float-division drift from excluding a version
        # whose module size sits exactly on the acceptance boundary.
        # Over-inclusion is harmless (the sampler still scores fairly).
        low = min(low, math.ceil(raw_low - 1e-9))
        high = max(high, math.floor(raw_high + 1e-9))
    low = max(low, _QR_MIN_VERSION)
    high = min(high, _QR_MAX_VERSION)
    if low > high:
        return range(0)
    return range(low, high + 1)

"""Differential recovery and bounded pixel-conversion regressions."""
from __future__ import annotations

import weakref

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter

from applicant_scout import screenshot as s
from support.qr_image import screenshot_canvas, synthetic_recovery_qr


_MODES = {
    "RGB": QImage.Format.Format_RGB888,
    "RGBA": QImage.Format.Format_RGBA8888,
    "P": QImage.Format.Format_Indexed8,
    "L": QImage.Format.Format_Grayscale8,
}


# Frozen pre-optimization recovery algorithm: compare actual output pixels,
# rather than comparing the optimized implementation to itself.
def _baseline_normalized_top_left_qr(img: QImage) -> QImage | None:
    """Recover a QR whose fractional UI scale blurred module boundaries.

    ApplicantScout's historical renderer placed the QR flush with TOPLEFT and
    used UI units as if they were physical pixels. At fractional effective
    scales that produces alternating module widths which zbar may reject even
    though module centres remain intact. Recognise the three finder patterns
    plus both timing rows, then rebuild an integer-pixel QR for one final zbar
    pass. This is only candidate recovery; APS1 parsing and CRC remain the
    ownership boundary used by callers.
    """
    gray = img.convertToFormat(_MODES["L"])
    width = s._white_edge_extent(gray, horizontal=True)
    height = s._white_edge_extent(gray, horizontal=False)
    if width is None or height is None:
        return None
    side = min(width, height)
    if side < s._QR_RECOVERY_MIN_SIDE_PX or abs(width - height) > max(2, side // 100):
        return None

    square = gray.copy(0, 0, side, side)
    best: tuple[tuple[int, int, int], QImage] | None = None
    for version in s._qr_recovery_candidate_versions(side):
        for quiet in s._QR_RECOVERY_QUIET_ZONES:
            candidate = s._sample_qr_recovery_candidate(
                square, side=side, version=version, quiet=quiet
            )
            if candidate is not None and (best is None or candidate[0] < best[0]):
                best = candidate
                if best[0][0] == 0:
                    return s._render_normalized_qr(best[1])
    return s._render_normalized_qr(best[1]) if best is not None else None


@pytest.mark.parametrize("mode", list(_MODES))
@pytest.mark.parametrize("case", [
    "manual", "white", "too-small", "rectangle", "qr-small", "qr-fractional",
    "qr-large", "short-edge",
])
def test_recovery_matches_frozen_baseline(mode: str, case: str):
    size = (1600, 1000) if case != "short-edge" else (1, 120)
    source = screenshot_canvas(*size)
    if case == "white":
        source.fill(Qt.GlobalColor.white)
    elif case in ("too-small", "rectangle"):
        side = 80 if case == "too-small" else 300
        with QPainter(source) as painter:
            painter.fillRect(0, 0, side, side + 10, Qt.GlobalColor.white)
    elif case.startswith("qr-"):
        version, module_px, quiet = {
            "qr-small": (1, 3, 2),
            "qr-fractional": (10, 6, 3),
            "qr-large": (29, 6, 2),
        }[case]
        qr = synthetic_recovery_qr(version, module_px, quiet)
        if case == "qr-fractional":
            qr = qr.scaled(361, 361)
        with QPainter(source) as painter:
            painter.drawImage(0, 0, qr)
    image = source.convertToFormat(_MODES[mode])
    expected = _baseline_normalized_top_left_qr(image)
    actual = s._normalized_top_left_qr(image)
    assert (actual is None) == (expected is None)
    if case in ("qr-fractional", "qr-large"):
        # The reference also uses the production renderer. Check the known
        # module pattern and restored four-module quiet zone independently.
        assert actual == synthetic_recovery_qr(version, module_px=4, quiet=4)
    if expected is not None:
        assert actual is not None
        assert actual.format() == expected.format()
        assert actual.size() == expected.size()
        # Qt compares pixel values while ignoring uninitialized scanline padding.
        assert actual == expected
    assert image.pixelColor(0, 0).isValid()


@pytest.mark.parametrize("recovery", [False, True])
def test_recovery_converts_only_edges_and_candidate_square(monkeypatch, recovery: bool):
    converted_sizes = []
    original = QImage.convertToFormat

    def convert(image, *args, **kwargs):
        converted_sizes.append((image.width(), image.height()))
        return original(image, *args, **kwargs)

    image = screenshot_canvas(3840, 2160, synthetic_recovery_qr(10) if recovery else None)
    monkeypatch.setattr(QImage, "convertToFormat", convert)
    normalized = s._normalized_top_left_qr(image)
    assert (normalized is not None) == recovery
    assert converted_sizes[0] == (3840, 2)
    assert sum(w * h for w, h in converted_sizes) < 3840 * 2160 // 20
    if recovery:
        assert converted_sizes == [(3840, 2), (2, 2160), (390, 390)]
    else:
        assert converted_sizes == [(3840, 2)]


@pytest.mark.parametrize("fail_at", [None, 1, 2, 3])
def test_recovery_closes_temporary_images_without_closing_source(monkeypatch, fail_at):
    temporary = []
    original_crop = QImage.copy
    original_convert = QImage.convertToFormat
    calls = 0

    def crop(image, *args, **kwargs):
        result = original_crop(image, *args, **kwargs)
        temporary.append(weakref.ref(result))
        return result

    def convert(image, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise RuntimeError("synthetic conversion failure")
        result = original_convert(image, *args, **kwargs)
        temporary.append(weakref.ref(result))
        return result

    image = screenshot_canvas(1600, 1000, synthetic_recovery_qr(10))
    monkeypatch.setattr(QImage, "copy", crop)
    monkeypatch.setattr(QImage, "convertToFormat", convert)
    if fail_at is None:
        assert s._normalized_top_left_qr(image) is not None
    else:
        with pytest.raises(RuntimeError, match="synthetic conversion failure"):
            s._normalized_top_left_qr(image)
    assert image.pixelColor(0, 0) == QColor(Qt.GlobalColor.white)
    assert temporary and all(allocated() is None for allocated in temporary)


@pytest.mark.parametrize("failure", ["sample", "render"])
def test_recovery_releases_temporaries_after_processing_failure(monkeypatch, failure: str):
    temporary = []
    original_convert = QImage.convertToFormat

    def convert(image, *args, **kwargs):
        result = original_convert(image, *args, **kwargs)
        temporary.append(weakref.ref(result))
        return result

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic processing failure")

    target = "_sample_qr_recovery_candidate" if failure == "sample" else "_render_normalized_qr"
    image = screenshot_canvas(1600, 1000, synthetic_recovery_qr(10))
    monkeypatch.setattr(QImage, "convertToFormat", convert)
    monkeypatch.setattr(s, target, fail)
    with pytest.raises(RuntimeError, match="synthetic processing failure"):
        s._normalized_top_left_qr(image)
    assert image.pixelColor(0, 0) == QColor(Qt.GlobalColor.white)
    assert temporary and all(allocated() is None for allocated in temporary)


@pytest.mark.parametrize("mode", list(_MODES))
@pytest.mark.parametrize("coordinate", [(0, 0), (1, 0), (0, 1)])
def test_recovery_edge_color_conversion_matches_baseline(mode, coordinate):
    source = screenshot_canvas(700, 550, synthetic_recovery_qr(10))
    # A high red channel alone must not pass the grayscale white threshold.
    source.setPixelColor(*coordinate, QColor(255, 120, 255))
    image = source.convertToFormat(_MODES[mode])
    assert _baseline_normalized_top_left_qr(image) is None
    assert s._normalized_top_left_qr(image) is None

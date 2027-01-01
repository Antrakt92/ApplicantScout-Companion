import threading

from PySide6.QtWidgets import QLabel

from applicant_scout.diagnostics import DiagnosticsDialog


class Watcher:
    def __init__(self, path):
        self._dir = path
        self._observer = object()
        self.alive = False
        self.calls = 0

    def _observer_is_healthy(self, observer):
        assert observer is self._observer
        assert threading.current_thread() is not threading.main_thread()
        return self.alive

    def ensure_running(self) -> bool:
        assert threading.current_thread() is not threading.main_thread()
        self.calls += 1
        self.alive = True
        return True


def texts(dialog):
    return [label.text() for label in dialog.findChildren(QLabel) if label.isVisible()]


def test_live_status_and_explicit_repair(qtbot, tmp_path):
    watcher = Watcher(tmp_path)
    status = {"Party": "Waiting for QR"}
    dialog = DiagnosticsDialog(None, lambda: status, lambda: watcher)
    qtbot.addWidget(dialog)
    dialog.show()
    assert not dialog.isModal()
    qtbot.waitUntil(lambda: "Stopped" in texts(dialog))
    assert "Readable" in texts(dialog)
    assert watcher.calls == 0
    dialog.repair_button.click()
    qtbot.waitUntil(lambda: "Watching" in texts(dialog))
    assert watcher.calls == 1
    status["Party"] = "3 members"
    qtbot.waitUntil(lambda: "3 members" in texts(dialog), timeout=2500)
    assert "Waiting for QR" not in texts(dialog)
    dialog.close()
    assert not dialog.isVisible()
    status.clear()
    dialog.show()
    assert "3 members" not in texts(dialog)


def test_reopening_does_not_show_verification_from_before_close(qtbot, tmp_path):
    watcher = Watcher(tmp_path)
    dialog = DiagnosticsDialog(None, dict, lambda: watcher)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.repair_button.click()
    qtbot.waitUntil(lambda: "verified" in dialog.message.text())
    assert "Watching" in texts(dialog)
    dialog.close()

    watcher.alive = False
    dialog.show()
    # The fresh result is delivered by the poll timer, after show() returns.
    assert "Watching" not in texts(dialog)
    assert "Readable" not in texts(dialog)
    assert "verified" not in dialog.message.text()
    qtbot.waitUntil(lambda: "Stopped" in texts(dialog))
    assert "Readable" in texts(dialog)
    assert watcher.calls == 1


def test_missing_folder_and_failed_repair_hide_details(qtbot, tmp_path):
    watcher = Watcher(tmp_path / "private-path")

    def fail():
        raise OSError("private-path")

    watcher.ensure_running = fail
    dialog = DiagnosticsDialog(None, dict, lambda: watcher)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(lambda: "Unavailable" in texts(dialog))
    dialog.repair_button.click()
    qtbot.waitUntil(lambda: "Could not restore" in dialog.message.text())
    assert "private-path" not in " ".join(texts(dialog))


def test_late_result_after_watcher_change_or_close(qtbot, tmp_path):
    previous = Watcher(tmp_path)
    current = previous
    entered, finish, done = threading.Event(), threading.Event(), threading.Event()

    def blocked_repair():
        entered.set()
        try:
            return finish.wait(3)
        finally:
            done.set()

    previous.ensure_running = blocked_repair
    dialog = DiagnosticsDialog(None, dict, lambda: current)
    qtbot.addWidget(dialog)
    dialog.show()
    try:
        dialog.repair_button.click()
        qtbot.waitUntil(entered.is_set)
        assert not done.is_set()
        current = Watcher(tmp_path)
        current.alive = True
        qtbot.waitUntil(lambda: "Watching" in texts(dialog), timeout=2500)
        assert current.calls == 0
        dialog.close()
    finally:
        finish.set()
    qtbot.waitUntil(done.is_set)
    current = None
    dialog.show()
    assert not dialog.repair_button.isEnabled()
    assert "Watching" not in texts(dialog)


def test_slow_folder_does_not_block_status_or_publish_after_reopen(
    qtbot, tmp_path, monkeypatch
):
    from applicant_scout import diagnostics

    entered, finish, done = threading.Event(), threading.Event(), threading.Event()
    watcher = Watcher(tmp_path)
    real_scandir = diagnostics.os.scandir

    def slow_scan(path):
        if path != tmp_path or entered.is_set():
            return real_scandir(path)
        entered.set()
        try:
            finish.wait(3)
            raise PermissionError("private-path")
        finally:
            done.set()

    monkeypatch.setattr(diagnostics.os, "scandir", slow_scan)
    status = {"Party": "No group"}
    dialog = DiagnosticsDialog(None, lambda: status, lambda: watcher)
    qtbot.addWidget(dialog)
    dialog.show()
    try:
        qtbot.waitUntil(entered.is_set)
        status["Party"] = "New group"
        qtbot.waitUntil(lambda: "New group" in texts(dialog), timeout=2000)
        assert not done.is_set()
        pending = dialog._pending
        for _ in range(3):
            dialog.close()
            dialog.show()
            assert dialog._pending is pending
        finish.set()
        qtbot.waitUntil(lambda: "Readable" in texts(dialog))
    finally:
        finish.set()
    qtbot.waitUntil(done.is_set)
    assert "Unavailable" not in texts(dialog)
